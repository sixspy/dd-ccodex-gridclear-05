"""SQLite 持久层：电力现货出清台。"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from models import PRODUCT, SKELETON, STUB_MODULES, TABLES

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
DB_PATH = DATA / "gridclear.db"
FIXTURES = ROOT / "fixtures"
FRONTEND = ROOT / "frontend"

# 并发段占位键：闸开改报与正式出清共用，按交割时段分键，败方只记争用痕
MUTEX_LOCK_KEY = "改报出清互斥"


def lease_holder(side: str, user: str) -> str:
    """互斥租约标识：同一用户的两笔并发请求也不可重入同一占位。"""
    import uuid

    return f"{side}:{user}:{uuid.uuid4().hex[:8]}"


def mutex_key(period_id: int) -> str:
    return f"{MUTEX_LOCK_KEY}:{period_id}"


PRODUCT_META: dict[str, Any] = {
    "product": PRODUCT,
    "skeleton": SKELETON,
    "tables": TABLES,
    "stubs": STUB_MODULES,
}


def connect() -> sqlite3.Connection:
    DATA.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def connect_write() -> sqlite3.Connection:
    """写事务专用连接：关闭隐式事务，由 write_tx 显式 BEGIN IMMEDIATE。"""
    conn = connect()
    conn.isolation_level = None
    return conn


def write_tx(conn: sqlite3.Connection):
    """BEGIN IMMEDIATE：闸态读取、锁占位与跨表落库处于同一写事务。"""
    return _ImmediateTx(conn)


class _ImmediateTx:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def __enter__(self):
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.conn.commit()
        else:
            self.conn.rollback()
        return False


def sha_password(password: str) -> str:
    import hashlib

    return hashlib.sha256(password.encode("utf-8")).hexdigest()


def now_iso() -> str:
    from datetime import datetime

    return datetime.now().isoformat(timespec="seconds")


SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  username TEXT PRIMARY KEY,
  password_sha TEXT NOT NULL,
  role TEXT NOT NULL,
  display_name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS market_days(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  trade_date TEXT UNIQUE NOT NULL,
  market_status TEXT NOT NULL,
  bid_deadline TEXT NOT NULL,
  remark TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS delivery_periods(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  market_day_id INTEGER NOT NULL,
  period_code TEXT NOT NULL,
  hour_start TEXT NOT NULL,
  hour_end TEXT NOT NULL,
  demand_mwh REAL NOT NULL DEFAULT 0,
  gate_state TEXT NOT NULL DEFAULT 'open',
  UNIQUE(market_day_id, period_code),
  FOREIGN KEY(market_day_id) REFERENCES market_days(id)
);

CREATE TABLE IF NOT EXISTS participants(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  participant_key TEXT UNIQUE NOT NULL,
  participant_name TEXT NOT NULL,
  category TEXT NOT NULL,
  status TEXT NOT NULL,
  contact TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS generating_units(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  unit_code TEXT UNIQUE NOT NULL,
  unit_name TEXT NOT NULL,
  owner_key TEXT NOT NULL,
  fuel_type TEXT NOT NULL,
  rated_mw REAL NOT NULL,
  min_output_mw REAL NOT NULL,
  status TEXT NOT NULL,
  grid_node TEXT NOT NULL,
  created_at TEXT NOT NULL,
  FOREIGN KEY(owner_key) REFERENCES participants(participant_key)
);

CREATE TABLE IF NOT EXISTS bid_segments(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  period_id INTEGER NOT NULL,
  unit_code TEXT NOT NULL,
  segment_no INTEGER NOT NULL,
  price_yuan_mwh REAL NOT NULL,
  quantity_mwh REAL NOT NULL,
  bid_status TEXT NOT NULL DEFAULT 'submitted',
  submitted_by TEXT NOT NULL,
  submitted_at TEXT NOT NULL,
  UNIQUE(period_id, unit_code, segment_no),
  FOREIGN KEY(period_id) REFERENCES delivery_periods(id),
  FOREIGN KEY(unit_code) REFERENCES generating_units(unit_code)
);

CREATE TABLE IF NOT EXISTS gate_states(
  period_id INTEGER PRIMARY KEY,
  state TEXT NOT NULL,
  closed_by TEXT,
  closed_at TEXT,
  FOREIGN KEY(period_id) REFERENCES delivery_periods(id)
);

CREATE TABLE IF NOT EXISTS clearing_runs(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  period_id INTEGER NOT NULL,
  run_mode TEXT NOT NULL,
  marginal_price REAL,
  total_cleared_mwh REAL,
  runner TEXT NOT NULL,
  created_at TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  FOREIGN KEY(period_id) REFERENCES delivery_periods(id)
);

CREATE TABLE IF NOT EXISTS clearing_snapshots(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER NOT NULL,
  period_id INTEGER NOT NULL,
  snapshot_status TEXT NOT NULL,
  sealed_at TEXT,
  sealed_by TEXT,
  marginal_price REAL NOT NULL,
  total_cleared_mwh REAL NOT NULL,
  detail_json TEXT NOT NULL,
  created_at TEXT NOT NULL,
  FOREIGN KEY(run_id) REFERENCES clearing_runs(id),
  FOREIGN KEY(period_id) REFERENCES delivery_periods(id)
);

CREATE TABLE IF NOT EXISTS settlement_entries(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  period_id INTEGER NOT NULL,
  unit_code TEXT NOT NULL,
  energy_mwh REAL NOT NULL,
  price_yuan_mwh REAL NOT NULL,
  amount_yuan REAL NOT NULL,
  entry_kind TEXT NOT NULL,
  snapshot_id INTEGER,
  created_at TEXT NOT NULL,
  created_by TEXT NOT NULL,
  FOREIGN KEY(period_id) REFERENCES delivery_periods(id),
  FOREIGN KEY(snapshot_id) REFERENCES clearing_snapshots(id)
);

CREATE TABLE IF NOT EXISTS congestion_locks(
  period_id INTEGER PRIMARY KEY,
  locked INTEGER NOT NULL DEFAULT 0,
  locked_by TEXT,
  locked_at TEXT,
  remark TEXT,
  FOREIGN KEY(period_id) REFERENCES delivery_periods(id)
);

CREATE TABLE IF NOT EXISTS imbalance_assessments(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  period_id INTEGER NOT NULL,
  assessed_mwh REAL NOT NULL,
  penalty_yuan REAL NOT NULL,
  assessment_kind TEXT NOT NULL,
  created_at TEXT NOT NULL,
  created_by TEXT NOT NULL,
  FOREIGN KEY(period_id) REFERENCES delivery_periods(id)
);

CREATE TABLE IF NOT EXISTS audit_logs(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  actor TEXT NOT NULL,
  action TEXT NOT NULL,
  target TEXT,
  detail_json TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS change_history(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  table_name TEXT NOT NULL,
  row_id INTEGER NOT NULL,
  field_name TEXT NOT NULL,
  old_value TEXT,
  new_value TEXT,
  changed_by TEXT NOT NULL,
  changed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS row_locks(
  lock_key TEXT PRIMARY KEY,
  holder TEXT NOT NULL,
  acquired_at TEXT NOT NULL,
  ttl_seconds INTEGER NOT NULL DEFAULT 300
);
"""


def write_audit(
    conn: sqlite3.Connection,
    actor: str,
    action: str,
    target: str,
    payload: dict | None = None,
) -> None:
    conn.execute(
        """INSERT INTO audit_logs(actor,action,target,detail_json,created_at)
           VALUES (?,?,?,?,?)""",
        (
            actor,
            action,
            target,
            json.dumps(payload or {}, ensure_ascii=False),
            now_iso(),
        ),
    )


def write_history(
    conn: sqlite3.Connection,
    table: str,
    row_id: int,
    field: str,
    old: Any,
    new: Any,
    actor: str,
) -> None:
    conn.execute(
        """INSERT INTO change_history(table_name,row_id,field_name,old_value,new_value,changed_by,changed_at)
           VALUES (?,?,?,?,?,?,?)""",
        (table, row_id, field, str(old), str(new), actor, now_iso()),
    )


def _load_json(name: str) -> list | dict:
    path = FIXTURES / name
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))


def seed_users(conn: sqlite3.Connection) -> None:
    seeds = (
        ("dispatcher", "grid123", "dispatcher", "出清调度席"),
        ("trader", "bid123", "trader", "申报值班"),
        ("viewer", "view123", "viewer", "只读监察"),
    )
    for username, password, role, display in seeds:
        conn.execute(
            """INSERT OR IGNORE INTO users(username,password_sha,role,display_name)
               VALUES (?,?,?,?)""",
            (username, sha_password(password), role, display),
        )


def seed_market(conn: sqlite3.Connection) -> None:
    days = _load_json("market_days.json")
    for row in days:
        exists = conn.execute(
            "SELECT id FROM market_days WHERE trade_date=?", (row["trade_date"],)
        ).fetchone()
        if exists:
            continue
        conn.execute(
            """INSERT INTO market_days(trade_date,market_status,bid_deadline,remark,created_at)
               VALUES (?,?,?,?,?)""",
            (
                row["trade_date"],
                row.get("market_status", "申报中"),
                row["bid_deadline"],
                row.get("remark", ""),
                row.get("created_at", now_iso()),
            ),
        )
    periods = _load_json("delivery_periods.json")
    for row in periods:
        md = conn.execute(
            "SELECT id FROM market_days WHERE trade_date=?", (row["trade_date"],)
        ).fetchone()
        if not md:
            continue
        exists = conn.execute(
            "SELECT id FROM delivery_periods WHERE market_day_id=? AND period_code=?",
            (md["id"], row["period_code"]),
        ).fetchone()
        if exists:
            continue
        conn.execute(
            """INSERT INTO delivery_periods(market_day_id,period_code,hour_start,hour_end,demand_mwh,gate_state)
               VALUES (?,?,?,?,?,?)""",
            (
                md["id"],
                row["period_code"],
                row["hour_start"],
                row["hour_end"],
                float(row.get("demand_mwh", 0)),
                row.get("gate_state", "open"),
            ),
        )


def seed_participants_and_units(conn: sqlite3.Connection) -> None:
    for row in _load_json("participants.json"):
        conn.execute(
            """INSERT OR IGNORE INTO participants(participant_key,participant_name,category,status,contact,created_at)
               VALUES (?,?,?,?,?,?)""",
            (
                row["participant_key"],
                row["participant_name"],
                row["category"],
                row.get("status", "在册"),
                row.get("contact", ""),
                row.get("created_at", now_iso()),
            ),
        )
    for row in _load_json("generating_units.json"):
        conn.execute(
            """INSERT OR IGNORE INTO generating_units(unit_code,unit_name,owner_key,fuel_type,rated_mw,min_output_mw,status,grid_node,created_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                row["unit_code"],
                row["unit_name"],
                row["owner_key"],
                row["fuel_type"],
                float(row["rated_mw"]),
                float(row["min_output_mw"]),
                row.get("status", "运行"),
                row["grid_node"],
                row.get("created_at", now_iso()),
            ),
        )


def seed_bids(conn: sqlite3.Connection) -> None:
    for row in _load_json("bid_segments.json"):
        per = conn.execute(
            """SELECT dp.id FROM delivery_periods dp
               JOIN market_days md ON md.id=dp.market_day_id
               WHERE md.trade_date=? AND dp.period_code=?""",
            (row["trade_date"], row["period_code"]),
        ).fetchone()
        if not per:
            continue
        conn.execute(
            """INSERT OR IGNORE INTO bid_segments(period_id,unit_code,segment_no,price_yuan_mwh,quantity_mwh,bid_status,submitted_by,submitted_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (
                per["id"],
                row["unit_code"],
                int(row["segment_no"]),
                float(row["price_yuan_mwh"]),
                float(row["quantity_mwh"]),
                row.get("bid_status", "submitted"),
                row.get("submitted_by", "trader"),
                row.get("submitted_at", now_iso()),
            ),
        )


def seed_gate_rows(conn: sqlite3.Connection) -> None:
    rows = conn.execute(
        "SELECT id, gate_state FROM delivery_periods ORDER BY id"
    ).fetchall()
    for r in rows:
        conn.execute(
            "INSERT OR IGNORE INTO gate_states(period_id,state) VALUES (?,?)",
            (r["id"], r["gate_state"]),
        )
        conn.execute(
            "INSERT OR IGNORE INTO congestion_locks(period_id,locked) VALUES (?,0)",
            (r["id"],),
        )


def init_db() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)
        seed_users(conn)
        seed_market(conn)
        seed_participants_and_units(conn)
        seed_bids(conn)
        seed_gate_rows(conn)
        conn.commit()


def dashboard_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    return {
        "market_days": conn.execute("SELECT COUNT(*) c FROM market_days").fetchone()["c"],
        "periods": conn.execute("SELECT COUNT(*) c FROM delivery_periods").fetchone()["c"],
        "units": conn.execute("SELECT COUNT(*) c FROM generating_units").fetchone()["c"],
        "bids": conn.execute("SELECT COUNT(*) c FROM bid_segments").fetchone()["c"],
        "clearings": conn.execute("SELECT COUNT(*) c FROM clearing_runs").fetchone()["c"],
        "snapshots": conn.execute("SELECT COUNT(*) c FROM clearing_snapshots").fetchone()["c"],
        "settlements_formal": conn.execute(
            "SELECT COUNT(*) c FROM settlement_entries WHERE entry_kind='formal'"
        ).fetchone()["c"],
        "meta": PRODUCT_META,
    }


def period_by_id(conn: sqlite3.Connection, period_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM delivery_periods WHERE id=?", (period_id,)
    ).fetchone()


def latest_snapshot_for_period(conn: sqlite3.Connection, period_id: int) -> sqlite3.Row | None:
    return conn.execute(
        """SELECT * FROM clearing_snapshots WHERE period_id=?
           ORDER BY id DESC LIMIT 1""",
        (period_id,),
    ).fetchone()


def sealed_snapshot_for_period(conn: sqlite3.Connection, period_id: int) -> sqlite3.Row | None:
    return conn.execute(
        """SELECT * FROM clearing_snapshots WHERE period_id=? AND snapshot_status='sealed'
           ORDER BY id DESC LIMIT 1""",
        (period_id,),
    ).fetchone()


def gate_is_closed(conn: sqlite3.Connection, period_id: int) -> bool:
    row = conn.execute(
        "SELECT state FROM gate_states WHERE period_id=?", (period_id,)
    ).fetchone()
    return bool(row and row["state"] == "closed")


def _mutex_row(conn: sqlite3.Connection, key: str) -> dict | None:
    """读占位键；已过 TTL 的残锁视为空闲。"""
    from datetime import datetime

    row = conn.execute(
        "SELECT lock_key,holder,acquired_at,ttl_seconds FROM row_locks WHERE lock_key=?",
        (key,),
    ).fetchone()
    if not row:
        return None
    try:
        acquired = datetime.fromisoformat(row["acquired_at"])
    except (TypeError, ValueError):
        return dict(row)
    if (datetime.now() - acquired).total_seconds() > row["ttl_seconds"]:
        return None
    return dict(row)


def mutex_holder(conn: sqlite3.Connection, key: str) -> str | None:
    row = _mutex_row(conn, key)
    return row["holder"] if row else None


def acquire_mutex(
    conn: sqlite3.Connection, key: str, holder: str, ttl_seconds: int = 300
) -> tuple[bool, str | None]:
    """在 write_tx 内原子占位；失败返回 (False, 现持有人)，不写业务表。"""
    busy = _mutex_row(conn, key)
    if busy and busy["holder"] != holder:
        return False, busy["holder"]
    conn.execute(
        """INSERT INTO row_locks(lock_key,holder,acquired_at,ttl_seconds)
           VALUES (?,?,?,?)
           ON CONFLICT(lock_key) DO UPDATE SET holder=excluded.holder,
             acquired_at=excluded.acquired_at, ttl_seconds=excluded.ttl_seconds""",
        (key, holder, now_iso(), ttl_seconds),
    )
    return True, None


def claim_mutex(key: str, holder: str, ttl_seconds: int = 300) -> tuple[bool, str | None]:
    """独立短事务占位：先于业务事务取得互斥，供对方快速拒写。"""
    conn = connect_write()
    try:
        with write_tx(conn):
            return acquire_mutex(conn, key, holder, ttl_seconds)
    finally:
        conn.close()


def drop_mutex(key: str, holder: str) -> bool:
    conn = connect_write()
    try:
        with write_tx(conn):
            return release_mutex(conn, key, holder)
    finally:
        conn.close()


@contextmanager
def mutex_guard(key: str, holder: str, ttl_seconds: int = 300):
    """占位-执行-释放：yield (ok, 现持有人)；失败时持有人供调用方落争用痕。

    另设看门狗：业务写若越过 TTL，执行中自动续约，避免临尾被对方抢入。
    """
    ok, busy = claim_mutex(key, holder, ttl_seconds)
    if not ok:
        yield (False, busy)
        return
    stop = threading.Event()

    def _keep_alive() -> None:
        conn = connect_write()
        try:
            while not stop.wait(max(1, ttl_seconds // 3)):
                with write_tx(conn):
                    conn.execute(
                        "UPDATE row_locks SET acquired_at=? WHERE lock_key=? AND holder=?",
                        (now_iso(), key, holder),
                    )
        except sqlite3.Error:
            pass
        finally:
            conn.close()

    dog = threading.Thread(target=_keep_alive, daemon=True)
    dog.start()
    try:
        yield (True, None)
    finally:
        stop.set()
        dog.join(5)
        drop_mutex(key, holder)


def release_mutex(conn: sqlite3.Connection, key: str, holder: str) -> bool:
    cur = conn.execute(
        "DELETE FROM row_locks WHERE lock_key=? AND holder=?", (key, holder)
    )
    return cur.rowcount > 0


def gate_display(conn: sqlite3.Connection, period_id: int, state: str) -> dict[str, Any]:
    """交易日历/看板共用的闸态口径，避免把闸开改报映成可出清。"""
    holder = mutex_holder(conn, mutex_key(period_id))
    bid_in_flight = bool(holder and holder.startswith("bid:"))
    clear_in_flight = bool(holder and holder.startswith("clear:"))
    if state == "closed" and not bid_in_flight and not clear_in_flight:
        label, allowed, tone = "已关闸·可出清", True, "closed"
    elif state == "closed" and clear_in_flight:
        label, allowed, tone = "正式出清在途·禁出清", False, "conflict"
    elif state == "closed":
        label, allowed, tone = "改报在途·禁出清", False, "conflict"
    elif bid_in_flight:
        label, allowed, tone = "闸开改报在途·禁出清", False, "conflict"
    elif clear_in_flight:
        label, allowed, tone = "正式出清在途·禁出清", False, "conflict"
    else:
        label, allowed, tone = "闸开申报中·禁出清", False, "open"
    return {
        "label": label,
        "tone": tone,
        "formal_clear_allowed": allowed,
        "bid_edit_in_flight": bid_in_flight,
        "clear_in_flight": clear_in_flight,
        "mutex_holder": holder,
    }


def congestion_is_locked(conn: sqlite3.Connection, period_id: int) -> bool:
    row = conn.execute(
        "SELECT locked FROM congestion_locks WHERE period_id=?", (period_id,)
    ).fetchone()
    return bool(row and row["locked"] == 1)