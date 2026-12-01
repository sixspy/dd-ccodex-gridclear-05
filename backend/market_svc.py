"""交易日历、主体、机组与申报曲线查询。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from auth import AuthHeader, require_trader_or_dispatcher, require_user
from db import (
    connect,
    connect_write,
    gate_display,
    gate_is_closed,
    lease_holder,
    mutex_guard,
    mutex_key,
    now_iso,
    write_audit,
    write_tx,
)

router = APIRouter(tags=["market"])


# 测试缝：改报批文已登记、落库前的在途窗口（生产环境为空操作）。
bid_in_flight_hook = lambda: None


def _writer():
    return connect_write()


class _GateClosedInFlight(Exception):
    """占位在手期间闸被另一路关掉：改报侧整笔拒写。"""


def _trace_conflict(user: str, key: str, side: str, holder: str | None) -> None:
    with connect() as trace_conn:
        write_audit(
            trace_conn, user, "改报锁争用", key, {"side": side, "holder": holder}
        )
        trace_conn.commit()


class BidSegmentIn(BaseModel):
    period_id: int
    unit_code: str
    segment_no: int
    price_yuan_mwh: float
    quantity_mwh: float


@router.get("/api/market/days")
def market_days(authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM market_days ORDER BY trade_date DESC"
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.get("/api/market/periods")
def delivery_periods(authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            """SELECT dp.*, md.trade_date
               FROM delivery_periods dp
               JOIN market_days md ON md.id=dp.market_day_id
               ORDER BY md.trade_date, dp.hour_start"""
        ).fetchall()
        items = []
        for r in rows:
            item = dict(r)
            item["gate_display"] = gate_display(conn, r["id"], r["gate_state"])
            items.append(item)
    return {"items": items}


@router.get("/api/market/participants")
def participants(authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM participants ORDER BY participant_key"
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.get("/api/market/units")
def generating_units(authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            """SELECT gu.*, p.participant_name AS owner_name
               FROM generating_units gu
               LEFT JOIN participants p ON p.participant_key=gu.owner_key
               ORDER BY gu.unit_code"""
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.get("/api/market/bids/{period_id}")
def bids_for_period(period_id: int, authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            """SELECT bs.*, gu.unit_name, gu.fuel_type
               FROM bid_segments bs
               JOIN generating_units gu ON gu.unit_code=bs.unit_code
               WHERE bs.period_id=?
               ORDER BY bs.unit_code, bs.segment_no""",
            (period_id,),
        ).fetchall()
    return {"period_id": period_id, "items": [dict(r) for r in rows]}


@router.post("/api/market/bids")
def submit_bid(body: BidSegmentIn, authorization: AuthHeader):
    """闸开改报价段：先占「改报出清互斥」再落库，与正式出清互斥。"""
    user = require_trader_or_dispatcher(authorization)
    holder = lease_holder("bid", user)
    key = mutex_key(body.period_id)
    probe = connect()
    try:
        if not probe.execute(
            "SELECT id FROM delivery_periods WHERE id=?", (body.period_id,)
        ).fetchone():
            raise HTTPException(404, "交割时段不存在")
        # 入口已关闸属普通闸门拒绝，不算争用，不留争用痕
        if gate_is_closed(probe, body.period_id):
            raise HTTPException(409, "申报闸已关，不可再报")
    finally:
        probe.close()

    try:
        with mutex_guard(key, holder) as (ok, busy_holder):
            if not ok:
                _trace_conflict(user, key, "bid", busy_holder)
                if busy_holder and busy_holder.startswith("bid:"):
                    raise HTTPException(409, "改报出清互斥：另一笔改报在途，本笔整笔拒写")
                raise HTTPException(409, "改报出清互斥：正式出清在途，改报整笔拒写")
            # 占位已登记（批文在途），尚未落库：正是与关闸/正式出清的对打窗口
            bid_in_flight_hook()
            conn = _writer()
            try:
                with write_tx(conn):
                    # 占位在手时复读闸态：窗口内被关闸则整笔拒写（甲路径）
                    if gate_is_closed(conn, body.period_id):
                        raise _GateClosedInFlight
                    conn.execute(
                        """INSERT INTO bid_segments(period_id,unit_code,segment_no,price_yuan_mwh,
               quantity_mwh,bid_status,submitted_by,submitted_at)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(period_id,unit_code,segment_no) DO UPDATE SET
                 price_yuan_mwh=excluded.price_yuan_mwh,
                 quantity_mwh=excluded.quantity_mwh,
                 submitted_by=excluded.submitted_by,
                 submitted_at=excluded.submitted_at""",
                        (
                            body.period_id,
                            body.unit_code,
                            body.segment_no,
                            body.price_yuan_mwh,
                            body.quantity_mwh,
                            "submitted",
                            user,
                            now_iso(),
                        ),
                    )
                    write_audit(
                        conn, user, "提交报价段", body.unit_code, body.model_dump()
                    )
            finally:
                conn.close()
    except _GateClosedInFlight:
        # 事务已回滚；留改报侧争用痕后再拒
        _trace_conflict(user, key, "bid", "gate:closed-in-flight")
        raise HTTPException(409, "申报闸已关，不可再报")
    return {"saved": True}


@router.get("/api/market/dashboard/{period_id}")
def period_dashboard(period_id: int, authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        per = conn.execute(
            """SELECT dp.*, md.trade_date
               FROM delivery_periods dp
               JOIN market_days md ON md.id=dp.market_day_id
               WHERE dp.id=?""",
            (period_id,),
        ).fetchone()
        if not per:
            raise HTTPException(404, "交割时段不存在")
        snap = conn.execute(
            """SELECT * FROM clearing_snapshots WHERE period_id=?
               ORDER BY id DESC LIMIT 1""",
            (period_id,),
        ).fetchone()
        gate = conn.execute(
            "SELECT state FROM gate_states WHERE period_id=?", (period_id,)
        ).fetchone()
        gate_state = gate["state"] if gate else "open"
        lock = conn.execute(
            "SELECT locked FROM congestion_locks WHERE period_id=?", (period_id,)
        ).fetchone()
        formal_sum = conn.execute(
            """SELECT COALESCE(SUM(energy_mwh),0) s FROM settlement_entries
               WHERE period_id=? AND entry_kind='formal'""",
            (period_id,),
        ).fetchone()["s"]
        display = gate_display(conn, period_id, gate_state)
    return {
        "period": dict(per),
        "gate_state": gate_state,
        "gate_display": display,
        "congestion_locked": bool(lock and lock["locked"]),
        "latest_snapshot": dict(snap) if snap else None,
        "formal_settlement_mwh": formal_sum,
    }