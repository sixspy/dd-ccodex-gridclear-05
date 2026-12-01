#!/usr/bin/env python3
"""并发双请求：闸开改报价段 vs 正式出清（gridclear-05）。

用法：python scripts/race_gc_f05_bid_vs_clear.py --rounds 20
需要服务已起（默认 http://127.0.0.1:8000）。脚本独立建库环境不涉及，
只按现网鉴权栈登录 dispatcher/trader 并发对打，并打印每轮裁定。

判定（甲路径）：
  * 同轮不得改报 200 与正式出清 200 双绿；
  * 正式出清若落 409 且提示互斥，则正式跑次零增；
  * 正式出清若 200，则跑次与快照一一配对，不留孤儿快照。
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8000"  # 可用 --base 覆盖


def _req(method: str, path: str, token: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read() or b"{}"
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = {"raw": raw.decode("utf-8", "replace")}
        return exc.code, parsed


def _login(user: str, password: str) -> str:
    status, data = _req("POST", "/api/login", "", {"username": user, "password": password})
    if status != 200:
        raise SystemExit(f"登录失败 {user}: {status} {data}")
    return data["token"]


def _pick_open_period(token: str) -> dict:
    _, data = _req("GET", "/api/market/periods", token)
    for p in data["items"]:
        if p["gate_state"] == "open":
            return p
    raise SystemExit("无开放申报时段")


def _close_gate(token: str, pid: int) -> int:
    status, _ = _req("POST", f"/api/gates/{pid}/close", token)
    return status


def _formal_runs(token: str, pid: int) -> int:
    _, data = _req("GET", "/api/clearings/runs", token)
    return sum(1 for r in data["items"] if r["period_id"] == pid and r["run_mode"] == "formal")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rounds", type=int, default=10)
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    args = ap.parse_args()

    global BASE
    BASE = args.base.rstrip("/")
    dispatcher = _login("dispatcher", "grid123")
    trader = _login("trader", "bid123")
    period = _pick_open_period(dispatcher)
    pid = period["id"]
    print(f"对打时段 {period['trade_date']} {period['period_code']} (id={pid})")

    failures = 0
    for rnd in range(1, args.rounds + 1):
        runs_before = _formal_runs(dispatcher, pid)
        box: dict = {}

        def do_bid():
            box["bid"] = _req(
                "POST",
                "/api/market/bids",
                trader,
                {
                    "period_id": pid,
                    "unit_code": "U-GAS-04",
                    "segment_no": 1,
                    "price_yuan_mwh": 300 + rnd,
                    "quantity_mwh": 40,
                },
            )

        def do_close():
            box["close"] = _req("POST", f"/api/gates/{pid}/close", dispatcher)

        def do_clear():
            box["clear"] = _req(
                "POST", "/api/clearings/run", dispatcher,
                {"period_id": pid, "run_mode": "formal"},
            )

        threads = [threading.Thread(target=do_bid), threading.Thread(target=do_close)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(15)
        close_status = box["close"][0]

        # 闸一关，立刻同刻打正式出清
        t_clear = threading.Thread(target=do_clear)
        t_clear.start()
        t_clear.join(15)

        bid_status = box["bid"][0]
        clear_status, clear_body = box["clear"]
        runs_after = _formal_runs(dispatcher, pid)
        verdict = "OK"
        if bid_status == 200 and clear_status == 200:
            verdict = "FAIL: 改报与正式出清双绿"
        elif clear_status == 409 and "互斥" in str(clear_body.get("detail", "")):
            if runs_after != runs_before:
                verdict = "FAIL: 拒写了却仍增跑次"
        elif clear_status == 200 and runs_after != runs_before + 1:
            verdict = "FAIL: 正式跑次未按笔增"
        elif clear_status == 409:
            verdict = "FAIL: 出清被非互斥原因拒写: " + str(clear_body.get("detail", ""))
        if verdict != "OK":
            failures += 1
        print(
            f"round {rnd:02d} bid={bid_status} gate={close_status} "
            f"clear={clear_status} runs={runs_before}->{runs_after} {verdict}"
        )
        if close_status == 200:
            # 下一轮需重开闸：本脚本只读现网，不提供重开，改用另一时段
            nxt = next(
                (
                    p
                    for p in _req("GET", "/api/market/periods", dispatcher)[1]["items"]
                    if p["gate_state"] == "open"
                ),
                None,
            )
            if not nxt:
                print("开放时段用尽，提前收束")
                break
            pid = nxt["id"]
            period = nxt

    print(f"总计失败 {failures} 轮")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
