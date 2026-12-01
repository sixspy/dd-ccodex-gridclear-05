"""gridclear-05 甲路径：闸开改申报与正式出清互斥。

正确性口径（甲）：闸开改报价与正式出清同刻冲突时，整笔拒写出清侧并同事务回滚，
正式跑次零增。本文件以夹具「闸开改报价段同时开正式出清」复现事故。
"""
from __future__ import annotations

import json
import threading

import pytest
from fastapi.testclient import TestClient

import market_svc
from app import app
from db import connect, init_db, now_iso

# 并发段占位键（本段禁止写进取舍册正文）
MUTEX_KEY = "改报出清互斥"


def _mutex_key(pid: int) -> str:
    return f"{MUTEX_KEY}:{pid}"


@pytest.fixture(autouse=True)
def _db(tmp_path, monkeypatch):
    monkeypatch.setattr("db.DB_PATH", tmp_path / "t.db")
    init_db()
    yield


def _auth(c: TestClient, user: str = "dispatcher", password: str = "grid123") -> dict:
    tok = c.post("/api/login", json={"username": user, "password": password}).json()[
        "token"
    ]
    return {"Authorization": "Bearer " + tok}


def _first_period(c: TestClient, h: dict) -> dict:
    return c.get("/api/market/periods", headers=h).json()["items"][0]


def _bid_row(pid: int, unit: str, seg: int) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM bid_segments WHERE period_id=? AND unit_code=? AND segment_no=?",
            (pid, unit, seg),
        ).fetchone()
    return dict(row) if row else None


def _formal_area(pid: int) -> dict:
    """正式区联查：跑次、快照、结算与孤儿快照。"""
    with connect() as conn:
        runs = conn.execute(
            "SELECT COUNT(*) c FROM clearing_runs WHERE period_id=? AND run_mode='formal'",
            (pid,),
        ).fetchone()["c"]
        snaps = conn.execute(
            """SELECT COUNT(*) c FROM clearing_snapshots cs
               JOIN clearing_runs cr ON cr.id=cs.run_id
               WHERE cs.period_id=? AND cr.run_mode='formal'""",
            (pid,),
        ).fetchone()["c"]
        settle = conn.execute(
            "SELECT COUNT(*) c FROM settlement_entries WHERE period_id=? AND entry_kind='formal'",
            (pid,),
        ).fetchone()["c"]
        orphans = conn.execute(
            """SELECT COUNT(*) c FROM clearing_runs cr
               LEFT JOIN clearing_snapshots cs ON cs.run_id=cr.id
               WHERE cr.period_id=? AND cr.run_mode='formal' AND cs.id IS NULL""",
            (pid,),
        ).fetchone()["c"]
    return {"runs": runs, "snapshots": snaps, "settlements": settle, "orphans": orphans}


def _traces(action: str = "改报锁争用") -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM audit_logs WHERE action=? ORDER BY id", (action,)
        ).fetchall()
    out = []
    for r in rows:
        item = dict(r)
        try:
            item["detail"] = json.loads(item.get("detail_json") or "{}")
        except ValueError:
            item["detail"] = {}
        out.append(item)
    return out


def _occupy_mutex(pid: int, holder: str, ttl: int = 300) -> None:
    with connect() as conn:
        conn.execute(
            """INSERT INTO row_locks(lock_key,holder,acquired_at,ttl_seconds)
               VALUES (?,?,?,?)""",
            (_mutex_key(pid), holder, now_iso(), ttl),
        )
        conn.commit()


class _PausingConn:
    """在改造后的钩子点暂停，制造“改报已占互斥、尚未落库”的同刻窗口。

    甲路径下改报先占「改报出清互斥」再落库，因此 hook 即窗口本身；
    此处仅在首次 await 前阻塞，不触碰任何 SQL。
    """

    def __init__(self, inner, gate_read, resume, state):
        self._inner = inner
        self._gate_read = gate_read
        self._resume = resume
        self._state = state

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return self._inner.__exit__(exc_type, exc, tb)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def test_fixture_open_gate_bid_edit_vs_formal_clearing_reproduces(monkeypatch):
    """夹具：闸开改报价段同时开正式出清，出清侧必须整笔拒写、跑次零增。"""
    c = TestClient(app)  # 调度侧独立客户端
    h = _auth(c)
    pid = _first_period(c, h)["id"]
    bid_client = TestClient(app)  # 申报侧独立客户端（TestClient 不可跨线程共享）
    hid = _auth(bid_client, "trader", "bid123")
    assert _bid_row(pid, "U-GAS-04", 1)["price_yuan_mwh"] == 320

    gate_read = threading.Event()
    resume = threading.Event()
    state = {"paused": False}
    real_connect = market_svc.connect

    def pause_once():
        if not state["paused"]:
            state["paused"] = True
            gate_read.set()
            assert resume.wait(10), "夹具未能释放改报线程"

    # 每个连接单独创建，避免跨线程复用 sqlite 句柄
    monkeypatch.setattr(
        market_svc,
        "connect",
        lambda: _PausingConn(real_connect(), gate_read, resume, state),
    )
    monkeypatch.setattr(market_svc, "bid_in_flight_hook", pause_once)

    box: dict = {}

    def do_bid():
        box["bid"] = bid_client.post(
            "/api/market/bids",
            headers=hid,
            json={
                "period_id": pid,
                "unit_code": "U-GAS-04",
                "segment_no": 1,
                "price_yuan_mwh": 111.0,
                "quantity_mwh": 55.0,
            },
        )

    t = threading.Thread(target=do_bid)
    t.start()
    try:
        assert gate_read.wait(10), "改报线程未抵达在途窗口"
        assert c.post(f"/api/gates/{pid}/close", headers=h).status_code == 200
        box["clear"] = c.post(
            "/api/clearings/run",
            headers=h,
            json={"period_id": pid, "run_mode": "formal"},
        )
    finally:
        resume.set()
        t.join(10)

    assert not t.is_alive()
    # 出清侧是甲路径的败方：整笔拒写、跑次零增
    assert box["clear"].status_code == 409, (
        "闸开改报与正式出清同刻冲突仍落 formal 出清跑次: " + box["clear"].text
    )
    assert _formal_area(pid) == {
        "runs": 0,
        "snapshots": 0,
        "settlements": 0,
        "orphans": 0,
    }
    # 改报一侧：闸已关则整笔拒写且不落半截数据；未关则落库
    if box["bid"].status_code == 200:
        assert _bid_row(pid, "U-GAS-04", 1)["price_yuan_mwh"] == 111.0
        assert _bid_row(pid, "U-GAS-04", 1)["quantity_mwh"] == 55.0
    else:
        assert box["bid"].status_code == 409
        assert _bid_row(pid, "U-GAS-04", 1)["price_yuan_mwh"] == 320
    # 出清侧败阵只留改报锁争用痕
    sides = [t_["detail"].get("side") for t_ in _traces()]
    assert "clear" in sides, _traces()


def test_open_gate_bid_edit_rejected_while_clearing_holds_mutex():
    """另一路持「改报出清互斥」时，闸开改报整笔拒写并留争用痕。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _first_period(c, h)["id"]
    hid = _auth(c, "trader", "bid123")
    before = _bid_row(pid, "U-GAS-04", 1)
    _occupy_mutex(pid, "clear:dispatcher")

    edit = c.post(
        "/api/market/bids",
        headers=hid,
        json={
            "period_id": pid,
            "unit_code": "U-GAS-04",
            "segment_no": 1,
            "price_yuan_mwh": 222.0,
            "quantity_mwh": 66.0,
        },
    )
    assert edit.status_code == 409, edit.text
    traces = _traces()
    assert traces, "败方未落改报锁争用痕"
    assert traces[-1]["target"] == _mutex_key(pid)
    assert traces[-1]["detail"].get("side") == "bid"
    after = _bid_row(pid, "U-GAS-04", 1)
    assert after["price_yuan_mwh"] == before["price_yuan_mwh"]
    assert after["quantity_mwh"] == before["quantity_mwh"]
    assert _formal_area(pid)["runs"] == 0


def test_closed_gate_edits_still_rejected_without_lock_trace():
    """关闸后改报仍 409，且不留下互斥争用痕。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _first_period(c, h)["id"]
    hid = _auth(c, "trader", "bid123")
    assert c.post(f"/api/gates/{pid}/close", headers=h).status_code == 200
    edit = c.post(
        "/api/market/bids",
        headers=hid,
        json={
            "period_id": pid,
            "unit_code": "U-GAS-04",
            "segment_no": 1,
            "price_yuan_mwh": 333.0,
            "quantity_mwh": 77.0,
        },
    )
    assert edit.status_code == 409
    assert _traces() == []


def test_trial_clearing_not_blocked_by_bid_edit_mutex():
    """试算不落正式封存链，不得被互斥误伤。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _first_period(c, h)["id"]
    _occupy_mutex(pid, "bid:trader")
    run = c.post(
        "/api/clearings/run",
        headers=h,
        json={"period_id": pid, "run_mode": "trial"},
    )
    assert run.status_code == 200
    assert run.json()["persisted_formal_snapshot"] is False
    assert _formal_area(pid)["runs"] == 0


def test_cross_table_write_is_one_transaction_no_orphan_run(monkeypatch):
    """出清跑次与快照跨表双写同事务：快照写失败则跑次同笔回滚。"""
    import sqlite3

    import clearing_svc

    c = TestClient(app)
    h = _auth(c)
    pid = _first_period(c, h)["id"]
    assert c.post(f"/api/gates/{pid}/close", headers=h).status_code == 200

    real_connect_write = clearing_svc.connect_write

    class _FailingSnapshotConn:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, params=()):
            if "INSERT INTO clearing_snapshots" in sql:
                raise sqlite3.OperationalError("注入：快照写入失败")
            return self._inner.execute(sql, params)

        def __enter__(self):
            return self._inner.__enter__()

        def __exit__(self, exc_type, exc, tb):
            return self._inner.__exit__(exc_type, exc, tb)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    monkeypatch.setattr(
        clearing_svc,
        "connect_write",
        lambda: _FailingSnapshotConn(real_connect_write()),
    )
    with pytest.raises(sqlite3.OperationalError):
        clearing_svc.run_clearing(
            clearing_svc.RunClearingIn(period_id=pid, run_mode="formal"),
            authorization=h["Authorization"],
        )
    assert _formal_area(pid) == {
        "runs": 0,
        "snapshots": 0,
        "settlements": 0,
        "orphans": 0,
    }


def test_mutex_is_per_period_not_global():
    """占位键按交割时段分键：别的时段在途不能误锁本时段。"""
    c = TestClient(app)
    h = _auth(c)
    ps = c.get("/api/market/periods", headers=h).json()["items"]
    first, second = ps[0], ps[1]
    hid = _auth(c, "trader", "bid123")
    _occupy_mutex(second["id"], "clear:dispatcher")
    ok = c.post(
        "/api/market/bids",
        headers=hid,
        json={
            "period_id": first["id"],
            "unit_code": "U-GAS-04",
            "segment_no": 1,
            "price_yuan_mwh": 210.0,
            "quantity_mwh": 45.0,
        },
    )
    assert ok.status_code == 200
    assert _bid_row(first["id"], "U-GAS-04", 1)["price_yuan_mwh"] == 210.0
    assert _traces() == []


def test_mutex_released_after_successful_bid():
    c = TestClient(app)
    h = _auth(c)
    pid = _first_period(c, h)["id"]
    hid = _auth(c, "trader", "bid123")
    for price in (205.0, 206.0, 207.0):
        r = c.post(
            "/api/market/bids",
            headers=hid,
            json={
                "period_id": pid,
                "unit_code": "U-GAS-04",
                "segment_no": 1,
                "price_yuan_mwh": price,
                "quantity_mwh": 40.0,
            },
        )
        assert r.status_code == 200, r.text
    with connect() as conn:
        left = conn.execute(
            "SELECT COUNT(*) c FROM row_locks WHERE lock_key=?", (_mutex_key(pid),)
        ).fetchone()["c"]
    assert left == 0
    assert _bid_row(pid, "U-GAS-04", 1)["price_yuan_mwh"] == 207.0


def test_mutex_released_after_formal_clearing():
    c = TestClient(app)
    h = _auth(c)
    pid = _first_period(c, h)["id"]
    assert c.post(f"/api/gates/{pid}/close", headers=h).status_code == 200
    run = c.post(
        "/api/clearings/run", headers=h, json={"period_id": pid, "run_mode": "formal"}
    )
    assert run.status_code == 200
    assert run.json()["persisted_formal_snapshot"] is True
    with connect() as conn:
        left = conn.execute(
            "SELECT COUNT(*) c FROM row_locks WHERE lock_key=?", (_mutex_key(pid),)
        ).fetchone()["c"]
    assert left == 0
    assert _formal_area(pid) == {"runs": 1, "snapshots": 1, "settlements": 0, "orphans": 0}


def test_expired_mutex_does_not_block():
    """过 TTL 的残锁视为空闲，不把可出清时段永久堵死。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _first_period(c, h)["id"]
    assert c.post(f"/api/gates/{pid}/close", headers=h).status_code == 200
    _occupy_mutex(pid, "bid:trader", ttl=1)
    with connect() as conn:
        conn.execute(
            "UPDATE row_locks SET acquired_at='2026-01-01T00:00:00' WHERE lock_key=?",
            (_mutex_key(pid),),
        )
        conn.commit()
    run = c.post(
        "/api/clearings/run", headers=h, json={"period_id": pid, "run_mode": "formal"}
    )
    assert run.status_code == 200, run.text
    assert _formal_area(pid)["runs"] == 1


def test_viewer_cannot_edit_bid_or_run_clearing():
    c = TestClient(app)
    h = _auth(c)
    pid = _first_period(c, h)["id"]
    vh = _auth(c, "viewer", "view123")
    bid = c.post(
        "/api/market/bids",
        headers=vh,
        json={
            "period_id": pid,
            "unit_code": "U-GAS-04",
            "segment_no": 1,
            "price_yuan_mwh": 999.0,
            "quantity_mwh": 1.0,
        },
    )
    assert bid.status_code == 403
    run = c.post(
        "/api/clearings/run", headers=vh, json={"period_id": pid, "run_mode": "trial"}
    )
    assert run.status_code == 403
    assert _formal_area(pid)["runs"] == 0
    assert _bid_row(pid, "U-GAS-04", 1)["price_yuan_mwh"] == 320


def test_locks_api_cannot_occupy_internal_mutex():
    c = TestClient(app)
    h = _auth(c)
    pid = _first_period(c, h)["id"]
    r = c.post(
        "/api/locks/acquire",
        headers=h,
        json={"lock_key": f"改报出清互斥:{pid}"},
    )
    assert r.status_code == 409
    with connect() as conn:
        left = conn.execute(
            "SELECT COUNT(*) c FROM row_locks WHERE lock_key=?", (_mutex_key(pid),)
        ).fetchone()["c"]
    assert left == 0


def test_gate_display_three_states():
    """闸开、闸开改报在途、关闸无在途，三种展示口径互不混淆。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _first_period(c, h)["id"]
    open_display = _first_period(c, h)["gate_display"]
    assert open_display["tone"] == "open"
    assert open_display["formal_clear_allowed"] is False
    assert open_display["bid_edit_in_flight"] is False
    assert "禁出清" in open_display["label"]

    _occupy_mutex(pid, "bid:trader")
    conflict = _first_period(c, h)["gate_display"]
    assert conflict["tone"] == "conflict"
    assert conflict["bid_edit_in_flight"] is True
    assert conflict["mutex_holder"] == "bid:trader"
    assert conflict["formal_clear_allowed"] is False

    with connect() as conn:
        conn.execute("DELETE FROM row_locks WHERE lock_key=?", (_mutex_key(pid),))
        conn.commit()
    assert c.post(f"/api/gates/{pid}/close", headers=h).status_code == 200
    closed = _first_period(c, h)["gate_display"]
    assert closed["tone"] == "closed"
    assert closed["formal_clear_allowed"] is True
    assert "可出清" in closed["label"]


def test_formal_settlement_still_requires_sealed_snapshot():
    """互斥改动不得绕开封存前置：未封存正式结算仍 409。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _first_period(c, h)["id"]
    assert c.post(f"/api/gates/{pid}/close", headers=h).status_code == 200
    run = c.post(
        "/api/clearings/run", headers=h, json={"period_id": pid, "run_mode": "formal"}
    )
    assert run.status_code == 200
    post = c.post("/api/settlements/post_formal", headers=h, json={"period_id": pid})
    assert post.status_code == 409
    assert _formal_area(pid)["settlements"] == 0


def test_contention_trace_has_holder_and_side_detail():
    c = TestClient(app)
    h = _auth(c)
    pid = _first_period(c, h)["id"]
    hid = _auth(c, "trader", "bid123")
    _occupy_mutex(pid, "clear:dispatcher")
    edit = c.post(
        "/api/market/bids",
        headers=hid,
        json={
            "period_id": pid,
            "unit_code": "U-GAS-04",
            "segment_no": 1,
            "price_yuan_mwh": 250.0,
            "quantity_mwh": 20.0,
        },
    )
    assert edit.status_code == 409
    trace = _traces()[-1]
    assert trace["actor"] == "trader"
    assert trace["detail"]["side"] == "bid"
    assert trace["detail"]["holder"] == "clear:dispatcher"
    assert trace["target"] == _mutex_key(pid)


def test_trial_run_does_not_take_mutex():
    """试算不动互斥键，跑完互斥表仍干净。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _first_period(c, h)["id"]
    assert c.post(
        "/api/clearings/run", headers=h, json={"period_id": pid, "run_mode": "trial"}
    ).status_code == 200
    with connect() as conn:
        left = conn.execute(
            "SELECT COUNT(*) c FROM row_locks WHERE lock_key=?", (_mutex_key(pid),)
        ).fetchone()["c"]
    assert left == 0
    assert _formal_area(pid)["runs"] == 0
