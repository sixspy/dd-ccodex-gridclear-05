"""gridclear-05 乙类假绿：交易日历页不得把开闸改报映成“可出清”。

甲路径口径下，闸开且在途改报时该时段必须显式“禁出清”，
日历页以服务端 gate_display 为准，不得再用裸 gate_state 上绿色。
"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import app
from db import connect, init_db, now_iso

ROOT = Path(__file__).resolve().parents[1]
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


def _period_row(c: TestClient, h: dict, pid: int) -> dict:
    items = c.get("/api/market/periods", headers=h).json()["items"]
    return next(p for p in items if p["id"] == pid)


def _occupy(pid: int, holder: str) -> None:
    with connect() as conn:
        conn.execute(
            """INSERT INTO row_locks(lock_key,holder,acquired_at,ttl_seconds)
               VALUES (?,?,?,?)""",
            (f"{MUTEX_KEY}:{pid}", holder, now_iso(), 300),
        )
        conn.commit()


def test_open_gate_with_bid_edit_is_not_green_clearable():
    c = TestClient(app)
    h = _auth(c)
    pid = c.get("/api/market/periods", headers=h).json()["items"][0]["id"]
    _occupy(pid, "bid:trader")

    row = _period_row(c, h, pid)
    display = row.get("gate_display")
    assert display is not None, "交易日历页缺 gate_display，开闸改报会被映成可出清假绿"
    assert display["formal_clear_allowed"] is False
    assert display["bid_edit_in_flight"] is True
    assert "禁出清" in display["label"]
    # 绿色仅留给“已关闸且无在途改报”
    assert display["tone"] != "closed"


def test_open_gate_without_edit_is_not_clearable_but_not_green():
    c = TestClient(app)
    h = _auth(c)
    pid = c.get("/api/market/periods", headers=h).json()["items"][0]["id"]
    display = _period_row(c, h, pid)["gate_display"]
    assert display["formal_clear_allowed"] is False
    assert display["bid_edit_in_flight"] is False
    assert display["tone"] == "open"


def test_closed_gate_and_no_edit_is_clearable_green():
    c = TestClient(app)
    h = _auth(c)
    pid = c.get("/api/market/periods", headers=h).json()["items"][0]["id"]
    assert c.post(f"/api/gates/{pid}/close", headers=h).status_code == 200
    display = _period_row(c, h, pid)["gate_display"]
    assert display["formal_clear_allowed"] is True
    assert display["tone"] == "closed"
    assert "可出清" in display["label"]


def test_calendar_view_binds_gate_display_not_raw_state():
    text = (ROOT / "frontend/js/views/calendar_view.js").read_text(encoding="utf-8")
    assert "gate_display" in text
    assert 'class="gate" :class="p.gate_state"' not in text


def test_bid_page_shows_batch_and_clearing_on_one_screen():
    """补叙戊：报价段批文与出清升降同屏。"""
    text = (ROOT / "frontend/js/views/bid_curves.js").read_text(encoding="utf-8")
    assert "报价段批文" in text
    assert "出清升降" in text


def test_dashboard_gate_display_matches_periods_list():
    c = TestClient(app)
    h = _auth(c)
    pid = c.get("/api/market/periods", headers=h).json()["items"][0]["id"]
    _occupy(pid, "bid:trader")
    row = _period_row(c, h, pid)["gate_display"]
    board = c.get(f"/api/market/dashboard/{pid}", headers=h).json()["gate_display"]
    assert board == row
    assert board["formal_clear_allowed"] is False


def test_gates_endpoint_also_reports_display():
    c = TestClient(app)
    h = _auth(c)
    pid = c.get("/api/market/periods", headers=h).json()["items"][0]["id"]
    _occupy(pid, "clear:dispatcher")
    gates = c.get("/api/gates", headers=h).json()["items"]
    row = next(g for g in gates if g["period_id"] == pid)
    assert row["gate_display"]["clear_in_flight"] is True
    assert row["gate_display"]["formal_clear_allowed"] is False
