"""gridclear-05 争用：两路抢「改报出清互斥」，败方只记痕，正式栏须红。"""
from __future__ import annotations

import json
import threading

import pytest
from fastapi.testclient import TestClient

from app import app
from db import connect, init_db, now_iso

MUTEX_KEY = "改报出清互斥"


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


def _periods(c: TestClient, h: dict) -> list[dict]:
    return c.get("/api/market/periods", headers=h).json()["items"]


def _formal_area(pid: int) -> dict:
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
    return {"runs": runs, "snapshots": snaps, "settlements": settle}


def _traces() -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM audit_logs WHERE action='改报锁争用' ORDER BY id"
        ).fetchall()
    out = []
    for r in rows:
        item = dict(r)
        item["detail"] = json.loads(item.get("detail_json") or "{}")
        out.append(item)
    return out


def _occupy(pid: int, holder: str) -> None:
    with connect() as conn:
        conn.execute(
            """INSERT INTO row_locks(lock_key,holder,acquired_at,ttl_seconds)
               VALUES (?,?,?,?)""",
            (f"{MUTEX_KEY}:{pid}", holder, now_iso(), 300),
        )
        conn.commit()


def _release(pid: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM row_locks WHERE lock_key=?", (f"{MUTEX_KEY}:{pid}",))
        conn.commit()


def test_bid_side_loses_trace_and_formal_column_stays_red():
    c = TestClient(app)
    h = _auth(c)
    hid = _auth(c, "trader", "bid123")
    pid = _periods(c, h)[0]["id"]
    _occupy(pid, "clear:dispatcher")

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
    assert edit.status_code == 409
    traces = _traces()
    assert traces and traces[-1]["detail"].get("side") == "bid"
    assert traces[-1]["target"] == f"{MUTEX_KEY}:{pid}"
    assert _formal_area(pid) == {"runs": 0, "snapshots": 0, "settlements": 0}


def test_clearing_side_loses_trace_and_writes_no_formal_row():
    c = TestClient(app)
    h = _auth(c)
    pid = _periods(c, h)[1]["id"]
    assert c.post(f"/api/gates/{pid}/close", headers=h).status_code == 200
    _occupy(pid, "bid:trader")

    run = c.post(
        "/api/clearings/run",
        headers=h,
        json={"period_id": pid, "run_mode": "formal"},
    )
    assert run.status_code == 409, run.text
    traces = _traces()
    assert traces and traces[-1]["detail"].get("side") == "clear"
    assert traces[-1]["detail"].get("holder") == "bid:trader"
    # 败阵占正式栏须红：跑次、快照、正式结算全零
    assert _formal_area(pid) == {"runs": 0, "snapshots": 0, "settlements": 0}


def test_release_then_clearing_succeeds_with_snapshot_pairing():
    c = TestClient(app)
    h = _auth(c)
    pid = _periods(c, h)[2]["id"]
    assert c.post(f"/api/gates/{pid}/close", headers=h).status_code == 200
    _occupy(pid, "bid:trader")
    assert (
        c.post(
            "/api/clearings/run",
            headers=h,
            json={"period_id": pid, "run_mode": "formal"},
        ).status_code
        == 409
    )
    _release(pid)
    ok = c.post(
        "/api/clearings/run",
        headers=h,
        json={"period_id": pid, "run_mode": "formal"},
    )
    assert ok.status_code == 200
    area = _formal_area(pid)
    assert area == {"runs": 1, "snapshots": 1, "settlements": 0}


def test_simultaneous_bid_and_clearing_never_both_land():
    """两路同刻对打：不得双绿；败阵若为出清，正式栏零增。"""
    c = TestClient(app)
    h = _auth(c)
    hid = _auth(c, "trader", "bid123")
    pid = _periods(c, h)[0]["id"]
    assert c.post(f"/api/gates/{pid}/close", headers=h).status_code == 200
    box: dict = {}

    def do_bid():
        box["bid"] = c.post(
            "/api/market/bids",
            headers=hid,
            json={
                "period_id": pid,
                "unit_code": "U-GAS-04",
                "segment_no": 1,
                "price_yuan_mwh": 240.0,
                "quantity_mwh": 40.0,
            },
        )

    def do_clear():
        box["clear"] = c.post(
            "/api/clearings/run",
            headers=h,
            json={"period_id": pid, "run_mode": "formal"},
        )

    t1 = threading.Thread(target=do_bid)
    t2 = threading.Thread(target=do_clear)
    t1.start()
    t2.start()
    t1.join(15)
    t2.join(15)
    assert not t1.is_alive() and not t2.is_alive()
    assert not (
        box["bid"].status_code == 200 and box["clear"].status_code == 200
    ), "改报与正式出清同刻双绿"
    area = _formal_area(pid)
    if box["clear"].status_code == 409 and "改报" in box["clear"].text:
        assert area["runs"] == 0
        assert any(t["detail"].get("side") == "clear" for t in _traces())
    if area["runs"] == 1:
        assert area["snapshots"] == 1


def test_repeated_bid_races_against_formal_never_double_green():
    """连续多轮：每轮只允许一边成功；出清败阵必零增。"""
    c = TestClient(app)
    h = _auth(c)
    per_list = _periods(c, h)
    hid = _auth(c, "trader", "bid123")
    for per in per_list:
        pid = per["id"]
        assert c.post(f"/api/gates/{pid}/close", headers=h).status_code == 200
        box: dict = {}

        def do_bid():
            box["bid"] = c.post(
                "/api/market/bids",
                headers=hid,
                json={
                    "period_id": pid,
                    "unit_code": "U-GAS-04",
                    "segment_no": 1,
                    "price_yuan_mwh": 260.0,
                    "quantity_mwh": 30.0,
                },
            )

        t = threading.Thread(target=do_bid)
        t.start()
        box["clear"] = c.post(
            "/api/clearings/run",
            headers=h,
            json={"period_id": pid, "run_mode": "formal"},
        )
        t.join(15)
        assert not t.is_alive()
        assert not (box["bid"].status_code == 200 and box["clear"].status_code == 200)
        area = _formal_area(pid)
        assert area["runs"] in (0, 1)
        assert area["snapshots"] == area["runs"]
        assert area["settlements"] == 0
        if box["clear"].status_code == 409:
            assert area["runs"] == 0


def test_two_formal_clears_same_period_serialize():
    """同一时段两路正式出清：一路成功、另一路拒写，不留双跑次。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _periods(c, h)[0]["id"]
    assert c.post(f"/api/gates/{pid}/close", headers=h).status_code == 200
    _occupy(pid, "clear:dispatcher")
    second = c.post(
        "/api/clearings/run", headers=h, json={"period_id": pid, "run_mode": "formal"}
    )
    assert second.status_code == 409
    assert _formal_area(pid)["runs"] == 0
    _release(pid)
    ok = c.post(
        "/api/clearings/run", headers=h, json={"period_id": pid, "run_mode": "formal"}
    )
    assert ok.status_code == 200
    assert _formal_area(pid) == {"runs": 1, "snapshots": 1, "settlements": 0}


def test_bid_side_loses_when_other_bid_holds_mutex():
    """两路改报抢同一时段：后到者拒写并留 bid 侧争用痕。"""
    c = TestClient(app)
    h = _auth(c)
    hid = _auth(c, "trader", "bid123")
    pid = _periods(c, h)[0]["id"]
    _occupy(pid, "bid:trader")
    edit = c.post(
        "/api/market/bids",
        headers=hid,
        json={
            "period_id": pid,
            "unit_code": "U-GAS-04",
            "segment_no": 1,
            "price_yuan_mwh": 231.0,
            "quantity_mwh": 12.0,
        },
    )
    assert edit.status_code == 409
    trace = _traces()[-1]
    assert trace["detail"]["side"] == "bid"
    assert trace["detail"]["holder"] == "bid:trader"
    assert _formal_area(pid)["runs"] == 0


def test_gate_close_wins_over_in_flight_bid_and_traces():
    """关闸先落库：在途改报整笔拒写，留 bid 侧争用痕，报价段不动。"""
    import gc_f05_bid_clear as base

    c = TestClient(app)
    h = _auth(c)
    pid = _periods(c, h)[0]["id"]
    bid_client = TestClient(app)
    hid = _auth(bid_client, "trader", "bid123")
    before = base._bid_row(pid, "U-GAS-04", 1)

    import market_svc

    gate_read = threading.Event()
    resume = threading.Event()
    state = {"paused": False}

    def pause_once():
        if not state["paused"]:
            state["paused"] = True
            gate_read.set()
            assert resume.wait(10)

    market_svc.bid_in_flight_hook = pause_once
    try:
        box: dict = {}

        def do_bid():
            box["bid"] = bid_client.post(
                "/api/market/bids",
                headers=hid,
                json={
                    "period_id": pid,
                    "unit_code": "U-GAS-04",
                    "segment_no": 1,
                    "price_yuan_mwh": 444.0,
                    "quantity_mwh": 44.0,
                },
            )

        t = threading.Thread(target=do_bid)
        t.start()
        assert gate_read.wait(10)
        assert c.post(f"/api/gates/{pid}/close", headers=h).status_code == 200
        resume.set()
        t.join(15)
    finally:
        market_svc.bid_in_flight_hook = lambda: None

    assert not t.is_alive()
    assert box["bid"].status_code == 409
    # 关闸与在途改报对打时，改报败阵留痕
    traces = _traces()
    assert any(t_["detail"].get("side") == "bid" for t_ in traces)
    after = base._bid_row(pid, "U-GAS-04", 1)
    assert after["price_yuan_mwh"] == before["price_yuan_mwh"]
    assert _formal_area(pid)["runs"] == 0
