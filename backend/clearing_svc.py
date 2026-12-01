"""出清演算：正式须已关闸；试算不写正式快照。"""
from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from auth import AuthHeader, require_dispatcher
from clearing_engine import merit_order_clear, replay_clearing_audit, validate_segment_curve
from db import (
    connect,
    connect_write,
    gate_is_closed,
    lease_holder,
    mutex_guard,
    mutex_key,
    now_iso,
    write_audit,
    write_tx,
)

router = APIRouter(tags=["clearing"])


def _trace_conflict(user: str, key: str, holder: str | None) -> None:
    with connect() as trace_conn:
        write_audit(
            trace_conn, user, "改报锁争用", key, {"side": "clear", "holder": holder}
        )
        trace_conn.commit()


class RunClearingIn(BaseModel):
    period_id: int
    run_mode: str = Field(pattern="^(formal|trial)$")
    price_cap: float = 1500.0


@router.get("/api/clearings/runs")
def list_runs(authorization: AuthHeader):
    from auth import require_user

    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            """SELECT cr.*, dp.period_code, md.trade_date
               FROM clearing_runs cr
               JOIN delivery_periods dp ON dp.id=cr.period_id
               JOIN market_days md ON md.id=dp.market_day_id
               ORDER BY cr.id DESC LIMIT 100"""
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.post("/api/clearings/run")
def run_clearing(body: RunClearingIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    formal = body.run_mode == "formal"
    key = mutex_key(body.period_id)
    holder = lease_holder("clear", user)

    if not formal:
        conn = connect_write()
        return _run_in_tx(conn, body, user, formal, key, holder)

    # 正式出清先占「改报出清互斥」；改报在途则整笔拒写，跑次零增
    with mutex_guard(key, holder) as (ok, busy_holder):
        if not ok:
            _trace_conflict(user, key, busy_holder)
            if busy_holder and busy_holder.startswith("clear:"):
                raise HTTPException(409, "改报出清互斥：另一笔正式出清在途，本笔整笔拒写")
            raise HTTPException(409, "改报出清互斥：改报在途，正式出清整笔拒写")
        conn = connect_write()
        return _run_in_tx(conn, body, user, formal, key, holder)


def _run_in_tx(conn, body, user, formal, key, holder):
    try:
        with write_tx(conn) as tx:
            per = tx.execute(
                "SELECT id, demand_mwh FROM delivery_periods WHERE id=?",
                (body.period_id,),
            ).fetchone()
            if not per:
                raise HTTPException(404, "交割时段不存在")

            if formal and not gate_is_closed(tx, body.period_id):
                raise HTTPException(409, "申报闸未关，禁止正式出清")

            segments = tx.execute(
                """SELECT unit_code, segment_no, price_yuan_mwh, quantity_mwh
                   FROM bid_segments WHERE period_id=? AND bid_status='submitted'""",
                (body.period_id,),
            ).fetchall()
            seg_list = [dict(s) for s in segments]
            issues = validate_segment_curve(seg_list)
            if issues:
                raise HTTPException(400, "报价段校验失败: " + "; ".join(issues[:3]))

            demand_slices = [
                {
                    "participant_key": "grid_demand",
                    "demand_mwh": float(per["demand_mwh"]),
                    "max_price_yuan_mwh": body.price_cap,
                }
            ]
            outcome = merit_order_clear(seg_list, demand_slices, price_cap=body.price_cap)
            audit_pack = replay_clearing_audit(outcome)
            payload = {
                "outcome": audit_pack,
                "slices": [
                    {
                        "unit_code": s.unit_code,
                        "segment_no": s.segment_no,
                        "cleared_mwh": s.cleared_mwh,
                        "offer_price": s.offer_price,
                    }
                    for s in outcome.slices
                ],
                "supply_stack": list(outcome.supply_stack),
            }

            cur = conn.execute(
                """INSERT INTO clearing_runs(period_id,run_mode,marginal_price,total_cleared_mwh,
               runner,created_at,payload_json)
               VALUES (?,?,?,?,?,?,?)""",
                (
                    body.period_id,
                    body.run_mode,
                    outcome.marginal_price,
                    outcome.total_cleared_mwh,
                    user,
                    now_iso(),
                    json.dumps(payload, ensure_ascii=False),
                ),
            )
            run_id = cur.lastrowid

            snapshot_status = "trial" if body.run_mode == "trial" else "pending_seal"
            snap_cur = conn.execute(
                """INSERT INTO clearing_snapshots(run_id,period_id,snapshot_status,marginal_price,
               total_cleared_mwh,detail_json,created_at)
               VALUES (?,?,?,?,?,?,?)""",
                (
                    run_id,
                    body.period_id,
                    snapshot_status,
                    outcome.marginal_price,
                    outcome.total_cleared_mwh,
                    json.dumps(payload, ensure_ascii=False),
                    now_iso(),
                ),
            )
            snapshot_id = snap_cur.lastrowid
            write_audit(
                conn,
                user,
                "跑出清",
                f"period:{body.period_id}",
                {"mode": body.run_mode, "run_id": run_id, "snapshot_id": snapshot_id},
            )
    finally:
        conn.close()

    return {
        "run_id": run_id,
        "snapshot_id": snapshot_id,
        "run_mode": body.run_mode,
        "marginal_price_yuan_mwh": outcome.marginal_price,
        "total_cleared_mwh": outcome.total_cleared_mwh,
        "persisted_formal_snapshot": body.run_mode == "formal",
        "audit": audit_pack,
    }
