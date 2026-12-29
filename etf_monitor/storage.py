"""本地存储：SQLite 保存配置/持仓/快照/信号，Parquet 保存行情与估值缓存。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime

import pandas as pd

from . import config as C
from . import rules_config as RC

SCHEMA = """
CREATE TABLE IF NOT EXISTS instruments (
    code TEXT PRIMARY KEY,
    name TEXT,
    type TEXT DEFAULT 'unclassified',
    target_weight REAL DEFAULT 0,
    index_code TEXT DEFAULT '',
    is_dividend INTEGER DEFAULT 0,
    is_qdii INTEGER DEFAULT 0,
    is_bond INTEGER DEFAULT 0,
    is_commodity INTEGER DEFAULT 0,
    dividend_yield_override REAL,
    grid_up_pct REAL,
    grid_down_pct REAL,
    pool_type TEXT DEFAULT 'core',
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS holdings (
    code TEXT PRIMARY KEY,
    shares REAL DEFAULT 0,
    cost_price REAL,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS snapshots (
    date TEXT,
    code TEXT,
    name TEXT,
    type TEXT,
    index_code TEXT,
    price REAL,
    nav REAL,
    nav_date TEXT,
    shares REAL,
    cost_price REAL,
    market_value REAL,
    current_weight REAL,
    target_weight REAL,
    deviation REAL,
    pe REAL,
    pe_pct REAL,
    pe_window TEXT,
    pb REAL,
    pb_pct REAL,
    pb_window TEXT,
    dividend_yield REAL,
    erp REAL,
    erp_pct REAL,
    max_drawdown_250d REAL,
    rsi6 REAL,
    corr_60d REAL,
    corr_250d REAL,
    dup_code TEXT,
    dup_corr REAL,
    premium_rate REAL,
    premium_grade TEXT,
    pnl_amount REAL,
    pnl_pct REAL,
    anchor_name TEXT,
    anchor_value TEXT,
    anchor_judge TEXT,
    anchor_state TEXT,
    anchor_priority TEXT,
    anchor_action TEXT,
    anchor_reason TEXT,
    fund_scale REAL,
    avg_amount_20d REAL,
    tracking_error REAL,
    tracking_difference REAL,
    quality_grade TEXT,
    quality_note TEXT,
    fee_rate REAL,
    fee_tip TEXT,
    stop_loss INTEGER,
    stop_soft INTEGER,
    grid_up_pct REAL,
    grid_down_pct REAL,
    status_tag TEXT,
    tags TEXT,
    data_date TEXT,
    valuation_date TEXT,
    notes TEXT,
    is_dividend INTEGER,
    is_qdii INTEGER,
    is_bond INTEGER,
    is_commodity INTEGER,
    ret_20d REAL,
    ret_60d REAL,
    excess_60d REAL,
    above_ma20 INTEGER,
    pool_type TEXT,
    rsi14 REAL,
    rsi14_rebound INTEGER,
    nav_ma20 REAL,
    nav_ma20_slope_pct REAL,
    ma50 REAL,
    low_60d REAL,
    premium_q20_1y REAL,
    premium_rank_1y REAL,
    fx_code TEXT,
    fx_rate REAL,
    fx_date TEXT,
    fx_ret_pct REAL,
    index_ret_pct REAL,
    iopv_est REAL,
    iopv_date TEXT,
    premium_basis TEXT,
    premium_lag REAL,
    premium_iopv REAL,
    subscribe_status TEXT,
    redeem_status TEXT,
    PRIMARY KEY (date, code)
);
CREATE TABLE IF NOT EXISTS signals (
    date TEXT,
    code TEXT,
    name TEXT,
    priority TEXT,
    action TEXT,
    reason TEXT,
    suggested_amount REAL,
    suggested_shares REAL,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS config (
    k TEXT PRIMARY KEY,
    v TEXT
);
CREATE TABLE IF NOT EXISTS execution_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT,
    name TEXT,
    action_type TEXT,
    plan_batches INTEGER DEFAULT 3,
    batch_amount REAL,
    executed_batches INTEGER DEFAULT 0,
    executed_amount REAL DEFAULT 0,
    last_exec_date TEXT,
    last_exec_price REAL,
    remaining_batches INTEGER,
    status TEXT DEFAULT '待执行',
    note TEXT,
    created_at TEXT,
    updated_at TEXT
);
"""

BATCH_PENDING = "待执行"
BATCH_RUNNING = "进行中"
BATCH_DONE = "已完成"
BATCH_CANCELLED = "已取消"
BATCH_ACTIVE_STATUSES = (BATCH_PENDING, BATCH_RUNNING)


@contextmanager
def _conn():
    C.DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(C.DB_PATH)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    with _conn() as conn:
        conn.executescript(SCHEMA)
        # 轻量迁移：给旧库补列
        cols = {r[1] for r in conn.execute("PRAGMA table_info(snapshots)").fetchall()}
        for col, typ in (
            ("dup_code", "TEXT"), ("dup_corr", "REAL"), ("pnl_amount", "REAL"), ("pnl_pct", "REAL"),
            ("anchor_name", "TEXT"), ("anchor_value", "TEXT"), ("anchor_judge", "TEXT"),
            ("anchor_state", "TEXT"), ("anchor_priority", "TEXT"), ("anchor_action", "TEXT"),
            ("anchor_reason", "TEXT"),
            ("fund_scale", "REAL"), ("avg_amount_20d", "REAL"), ("tracking_error", "REAL"),
            ("tracking_difference", "REAL"),
            ("quality_grade", "TEXT"), ("quality_note", "TEXT"),
            ("fee_rate", "REAL"), ("fee_tip", "TEXT"),
            ("rsi6", "REAL"), ("premium_grade", "TEXT"),
            ("stop_loss", "INTEGER"), ("stop_soft", "INTEGER"),
            ("grid_up_pct", "REAL"), ("grid_down_pct", "REAL"),
            ("ret_20d", "REAL"), ("ret_60d", "REAL"), ("excess_60d", "REAL"),
            ("above_ma20", "INTEGER"), ("pool_type", "TEXT"),
            ("rsi14", "REAL"), ("rsi14_rebound", "INTEGER"), ("nav_ma20", "REAL"),
            ("nav_ma20_slope_pct", "REAL"), ("ma50", "REAL"), ("low_60d", "REAL"),
            ("rsi14_prev", "REAL"), ("rsi14_recent_min", "REAL"),
            ("rsi14_fade", "INTEGER"), ("daily_chg_pct", "REAL"),
            ("flow_prev5_wan", "REAL"), ("flow_inflow_streak", "INTEGER"),
            ("flow_outflow_streak", "INTEGER"),
            ("premium_q20_1y", "REAL"), ("premium_rank_1y", "REAL"),
            ("fx_code", "TEXT"), ("fx_rate", "REAL"), ("fx_date", "TEXT"),
            ("fx_ret_pct", "REAL"), ("index_ret_pct", "REAL"),
            ("iopv_est", "REAL"), ("iopv_date", "TEXT"), ("premium_basis", "TEXT"),
            ("premium_lag", "REAL"), ("premium_iopv", "REAL"),
            ("subscribe_status", "TEXT"), ("redeem_status", "TEXT"),
            ("nav_source", "TEXT"), ("ths_snapshot_price", "REAL"), ("ths_snapshot_time", "TEXT"),
            ("volume_ratio_20d", "REAL"), ("au_date", "TEXT"), ("au_daily_chg_pct", "REAL"),
            ("au_stabilized", "INTEGER"), ("au_big_drop_volume", "INTEGER"),
            ("high_120d", "REAL"), ("flow_date", "TEXT"), ("share_latest", "REAL"),
            ("flow_1d_wan", "REAL"), ("flow_5d_wan", "REAL"), ("flow_20d_wan", "REAL"),
            ("share_ytd_chg_pct", "REAL"), ("flow_eased", "INTEGER"), ("flow_accel", "INTEGER"),
            ("cash_yield_short_ann", "REAL"), ("cash_yield_long_ann", "REAL"), ("cash_yield_year_ann", "REAL"),
            ("cash_repo_rate", "REAL"), ("cash_repo_spread_bp", "REAL"), ("cash_worst_day_pct", "REAL"),
            ("cash_worst_day_date", "TEXT"), ("cash_credit_shock", "INTEGER"),
            ("nav_low_20d", "REAL"),
            ("main_flow_date", "TEXT"), ("main_flow_1d_wan", "REAL"), ("main_flow_5d_wan", "REAL"),
            ("main_flow_prev5_wan", "REAL"), ("main_flow_10d_wan", "REAL"),
            ("main_flow_inflow_streak", "INTEGER"), ("prior_low_20d", "REAL"),
        ):
            if col not in cols:
                conn.execute(f"ALTER TABLE snapshots ADD COLUMN {col} {typ}")
        icols = {r[1] for r in conn.execute("PRAGMA table_info(instruments)").fetchall()}
        for col, typ in (("dividend_yield_override", "REAL"), ("grid_up_pct", "REAL"), ("grid_down_pct", "REAL"),
                         ("pool_type", "TEXT DEFAULT 'core'")):
            if col not in icols:
                conn.execute(f"ALTER TABLE instruments ADD COLUMN {col} {typ}")
    # 首次运行写入默认标的池
    with _conn() as conn:
        n = conn.execute("SELECT COUNT(*) FROM instruments").fetchone()[0]
    if n == 0:
        now = datetime.now().isoformat(timespec="seconds")
        rows = [
            (p["code"], p["name"], C.TYPE_UNCLASSIFIED, 0.0, p["index_code"], 0, 0, 0, 0, now)
            for p in C.DEFAULT_POOL
        ]
        with _conn() as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO instruments "
                "(code, name, type, target_weight, index_code, is_dividend, is_qdii, is_bond, is_commodity, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                rows,
            )
    # 目标权重默认种子（仅首次；用户页面保存过的值不覆盖）
    apply_target_seed()
    # 卫星池默认配置与 pool_type 种子（仅首次）
    apply_satellite_seed()


def apply_satellite_seed() -> None:
    """首次写入卫星池默认代码列表与 pool_type 种子（不覆盖用户已保存的配置）。"""
    if str(get_config("satellite_pool", "") or "") == "":
        set_config("satellite_pool", [p["code"] for p in RC.SATELLITE_POOL])
    if str(get_config("pool_type_seed_applied", "") or "") == "1":
        return
    with _conn() as conn:
        for code, pt in RC.POOL_TYPE_SEED.items():
            conn.execute(
                "UPDATE instruments SET pool_type=? WHERE code=? AND (pool_type IS NULL OR pool_type='' OR pool_type='core')",
                (pt, code),
            )
    set_config("pool_type_seed_applied", "1")


def apply_target_seed() -> bool:
    """首次初始化目标权重种子（见 rules_config.TARGET_WEIGHTS_SEED / TARGET_CASH_SEED）。

    - 用户页面保存过配置（targets_user_saved=1）→ 不覆盖；
    - 任意标的目标权重 >0（视为已有用户配置）→ 不覆盖；
    - 已应用过种子（target_seed_applied=1）→ 不重复；
    返回是否写入了种子。
    """
    if str(get_config("targets_user_saved", "") or "") == "1":
        return False
    if str(get_config("target_seed_applied", "") or "") == "1":
        return False
    with _conn() as conn:
        rows = conn.execute("SELECT code, target_weight FROM instruments").fetchall()
        if not rows:
            return False
        if any((r[1] or 0) > 0 for r in rows):
            # 已有目标权重（用户/历史配置），视为已配置，不覆盖
            seeded = False
        else:
            now = datetime.now().isoformat(timespec="seconds")
            for code, w in RC.TARGET_WEIGHTS_SEED.items():
                conn.execute("UPDATE instruments SET target_weight=?, updated_at=? WHERE code=?",
                             (float(w), now, code))
            seeded = True
    set_config("target_seed_applied", "1")
    if seeded:
        set_config("target_cash_pct", float(RC.TARGET_CASH_SEED))
    return seeded


# ---------------------------------------------------------------------------
# instruments / holdings
# ---------------------------------------------------------------------------
def load_instruments() -> pd.DataFrame:
    with _conn() as conn:
        df = pd.read_sql_query(
            "SELECT code, name, type, target_weight, index_code, "
            "is_dividend, is_qdii, is_bond, is_commodity, dividend_yield_override, "
            "grid_up_pct, grid_down_pct, pool_type "
            "FROM instruments ORDER BY rowid",
            conn,
        )
    df["code"] = df["code"].astype(str).str.zfill(6)
    return df


def save_instruments(df: pd.DataFrame) -> None:
    now = datetime.now().isoformat(timespec="seconds")
    with _conn() as conn:
        for r in df.to_dict("records"):
            conn.execute(
                "INSERT INTO instruments (code, name, type, target_weight, index_code, "
                "is_dividend, is_qdii, is_bond, is_commodity, dividend_yield_override, "
                "grid_up_pct, grid_down_pct, pool_type, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(code) DO UPDATE SET name=excluded.name, type=excluded.type, "
                "target_weight=excluded.target_weight, index_code=excluded.index_code, "
                "is_dividend=excluded.is_dividend, is_qdii=excluded.is_qdii, "
                "is_bond=excluded.is_bond, is_commodity=excluded.is_commodity, "
                "dividend_yield_override=excluded.dividend_yield_override, "
                "grid_up_pct=excluded.grid_up_pct, grid_down_pct=excluded.grid_down_pct, "
                "pool_type=excluded.pool_type, updated_at=excluded.updated_at",
                (
                    r["code"], r.get("name"), r.get("type", C.TYPE_UNCLASSIFIED),
                    float(r.get("target_weight") or 0), r.get("index_code") or "",
                    int(r.get("is_dividend") or 0), int(r.get("is_qdii") or 0),
                    int(r.get("is_bond") or 0), int(r.get("is_commodity") or 0),
                    _none_if_nan(r.get("dividend_yield_override")),
                    _none_if_nan(r.get("grid_up_pct")), _none_if_nan(r.get("grid_down_pct")),
                    r.get("pool_type") or "core", now,
                ),
            )


def delete_instruments(codes: list[str]) -> None:
    if not codes:
        return
    with _conn() as conn:
        conn.executemany("DELETE FROM instruments WHERE code=?", [(c,) for c in codes])


def load_holdings() -> pd.DataFrame:
    with _conn() as conn:
        df = pd.read_sql_query("SELECT code, shares, cost_price FROM holdings", conn)
    if df.empty:
        return pd.DataFrame(columns=["code", "shares", "cost_price"])
    df["code"] = df["code"].astype(str).str.zfill(6)
    return df


def save_holdings(df: pd.DataFrame) -> None:
    now = datetime.now().isoformat(timespec="seconds")
    with _conn() as conn:
        for r in df.to_dict("records"):
            conn.execute(
                "INSERT INTO holdings (code, shares, cost_price, updated_at) VALUES (?,?,?,?) "
                "ON CONFLICT(code) DO UPDATE SET shares=excluded.shares, "
                "cost_price=excluded.cost_price, updated_at=excluded.updated_at",
                (r["code"], float(r.get("shares") or 0), r.get("cost_price"), now),
            )


# ---------------------------------------------------------------------------
# snapshots / signals
# ---------------------------------------------------------------------------
def save_snapshot(snapshot_date: str, diag: pd.DataFrame) -> None:
    cols = [
        "date", "code", "name", "type", "index_code", "price", "nav", "nav_date",
        "nav_source", "ths_snapshot_price", "ths_snapshot_time", "shares",
        "cost_price", "market_value", "current_weight", "target_weight", "deviation",
        "pe", "pe_pct", "pe_window", "pb", "pb_pct", "pb_window", "dividend_yield",
        "erp", "erp_pct", "max_drawdown_250d", "rsi6", "corr_60d", "corr_250d", "dup_code", "dup_corr",
        "premium_rate", "premium_grade", "pnl_amount", "pnl_pct",
        "anchor_name", "anchor_value", "anchor_judge", "anchor_state",
        "anchor_priority", "anchor_action", "anchor_reason",
        "fund_scale", "avg_amount_20d", "tracking_error", "tracking_difference",
        "quality_grade", "quality_note", "fee_rate", "fee_tip",
        "stop_loss", "stop_soft", "grid_up_pct", "grid_down_pct",
        "status_tag", "tags", "data_date", "valuation_date", "notes",
        "is_dividend", "is_qdii", "is_bond", "is_commodity",
        "ret_20d", "ret_60d", "excess_60d", "above_ma20", "pool_type",
        "rsi14", "rsi14_rebound", "rsi14_prev", "rsi14_recent_min", "rsi14_fade", "daily_chg_pct",
        "nav_ma20", "nav_ma20_slope_pct",
        "ma50", "low_60d", "nav_low_20d", "volume_ratio_20d", "au_date", "au_daily_chg_pct",
        "au_stabilized", "au_big_drop_volume", "premium_q20_1y", "premium_rank_1y",
        "high_120d", "flow_date", "share_latest", "flow_1d_wan", "flow_5d_wan",
        "flow_prev5_wan", "flow_inflow_streak", "flow_outflow_streak",
        "flow_20d_wan", "share_ytd_chg_pct", "flow_eased", "flow_accel",
        "main_flow_date", "main_flow_1d_wan", "main_flow_5d_wan", "main_flow_prev5_wan",
        "main_flow_10d_wan", "main_flow_inflow_streak", "prior_low_20d",
        "cash_yield_short_ann", "cash_yield_long_ann", "cash_yield_year_ann",
        "cash_repo_rate", "cash_repo_spread_bp", "cash_worst_day_pct",
        "cash_worst_day_date", "cash_credit_shock",
        "fx_code", "fx_rate", "fx_date", "fx_ret_pct", "index_ret_pct",
        "iopv_est", "iopv_date", "premium_basis", "premium_lag", "premium_iopv",
        "subscribe_status", "redeem_status",
    ]
    df = diag.copy()
    # 快照日期以入参为准（快照日与行情日解耦：diag 内的 date 列可能仍是上一日）
    df["date"] = snapshot_date
    if "tags" in df.columns:
        df["tags"] = df["tags"].apply(lambda x: json.dumps(x, ensure_ascii=False) if isinstance(x, (list, tuple)) else x)
    for c in cols:
        if c not in df.columns:
            df[c] = None
    placeholders = ",".join(["?"] * len(cols))
    with _conn() as conn:
        conn.execute("DELETE FROM snapshots WHERE date=?", (snapshot_date,))
        conn.executemany(
            f"INSERT OR REPLACE INTO snapshots ({','.join(cols)}) VALUES ({placeholders})",
            [tuple(_py(rec[c]) for c in cols) for rec in df[cols].to_dict("records")],
        )


def load_snapshot(snapshot_date: str | None = None) -> pd.DataFrame:
    with _conn() as conn:
        if snapshot_date is None:
            row = conn.execute("SELECT MAX(date) FROM snapshots").fetchone()
            if not row or not row[0]:
                return pd.DataFrame(columns=C.DIAG_COLUMNS)
            snapshot_date = row[0]
        df = pd.read_sql_query("SELECT * FROM snapshots WHERE date=? ORDER BY code", conn, params=(snapshot_date,))
    if df.empty:
        return df
    df["tags"] = df["tags"].apply(lambda x: json.loads(x) if isinstance(x, str) and x.startswith("[") else ([] if pd.isna(x) else x))
    return df


def list_snapshot_dates() -> list[str]:
    with _conn() as conn:
        rows = conn.execute("SELECT DISTINCT date FROM snapshots ORDER BY date DESC").fetchall()
    return [r[0] for r in rows if r[0]]


def save_signals(snapshot_date: str, signals: list[dict]) -> None:
    now = datetime.now().isoformat(timespec="seconds")
    with _conn() as conn:
        conn.execute("DELETE FROM signals WHERE date=?", (snapshot_date,))
        conn.executemany(
            "INSERT INTO signals (date, code, name, priority, action, reason, suggested_amount, suggested_shares, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            [
                (
                    snapshot_date, s.get("code"), s.get("name"), s.get("priority"), s.get("action"),
                    s.get("reason"), s.get("suggested_amount"), s.get("suggested_shares"), now,
                )
                for s in signals
            ],
        )


def load_signals(snapshot_date: str | None = None) -> list[dict]:
    with _conn() as conn:
        if snapshot_date is None:
            row = conn.execute("SELECT MAX(date) FROM signals").fetchone()
            if not row or not row[0]:
                return []
            snapshot_date = row[0]
        cur = conn.execute(
            "SELECT date, code, name, priority, action, reason, suggested_amount, suggested_shares "
            "FROM signals WHERE date=? ORDER BY priority, code",
            (snapshot_date,),
        )
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


# ---------------------------------------------------------------------------
# config kv
# ---------------------------------------------------------------------------
def get_config(key: str, default=None):
    with _conn() as conn:
        row = conn.execute("SELECT v FROM config WHERE k=?", (key,)).fetchone()
    if not row:
        return default
    try:
        return json.loads(row[0])
    except Exception:
        return row[0]


def set_config(key: str, value) -> None:
    with _conn() as conn:
        conn.execute(
            "INSERT INTO config (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
            (key, json.dumps(value, ensure_ascii=False)),
        )


# ---------------------------------------------------------------------------
# execution_batches：分批执行批次跟踪（R-63）
# ---------------------------------------------------------------------------
_BATCH_COLS = [
    "id", "code", "name", "action_type", "plan_batches", "batch_amount",
    "executed_batches", "executed_amount", "last_exec_date", "last_exec_price",
    "remaining_batches", "status", "note", "created_at", "updated_at",
]


def _batch_status(plan: int, executed: int, current: str | None = None) -> tuple[int, str]:
    remaining = max(int(plan or 0) - int(executed or 0), 0)
    if current == BATCH_CANCELLED:
        return remaining, BATCH_CANCELLED
    if remaining <= 0 and int(plan or 0) > 0:
        return remaining, BATCH_DONE
    if int(executed or 0) > 0:
        return remaining, BATCH_RUNNING
    return remaining, BATCH_PENDING


def list_batches(status: str | None = None) -> pd.DataFrame:
    with _conn() as conn:
        if status:
            df = pd.read_sql_query(
                "SELECT * FROM execution_batches WHERE status=? ORDER BY id DESC", conn, params=(status,)
            )
        else:
            df = pd.read_sql_query("SELECT * FROM execution_batches ORDER BY id DESC", conn)
    if df.empty:
        return pd.DataFrame(columns=_BATCH_COLS)
    return df


def get_batch(batch_id: int) -> dict | None:
    with _conn() as conn:
        cur = conn.execute("SELECT * FROM execution_batches WHERE id=?", (int(batch_id),))
        row = cur.fetchone()
        if not row:
            return None
        cols = [d[0] for d in cur.description]
        return dict(zip(cols, row))


def create_batch(code: str, name: str, action_type: str, plan_batches: int = 3,
                 batch_amount: float | None = None, note: str = "") -> int:
    """新建批次记录：remaining = plan_batches，status = 待执行。"""
    plan = max(int(plan_batches or 1), 1)
    now = datetime.now().isoformat(timespec="seconds")
    with _conn() as conn:
        cur = conn.execute(
            "INSERT INTO execution_batches (code, name, action_type, plan_batches, batch_amount, "
            "executed_batches, executed_amount, remaining_batches, status, note, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (str(code).zfill(6), name, action_type, plan, _none_if_nan(batch_amount),
             0, 0.0, plan, BATCH_PENDING, note or "", now, now),
        )
        return int(cur.lastrowid)


def mark_batch_executed(batch_id: int, price: float | None = None,
                        exec_date: str | None = None, amount: float | None = None) -> dict | None:
    """标记本批已执行：executed_batches+1、累计 executed_amount、last_exec_date/price，重算 remaining/status。"""
    b = get_batch(batch_id)
    if not b or b.get("status") == BATCH_CANCELLED:
        return b
    plan = int(b.get("plan_batches") or 0)
    executed = int(b.get("executed_batches") or 0)
    if plan > 0 and executed >= plan:
        return b
    add_amt = _none_if_nan(amount)
    if add_amt is None:
        add_amt = _none_if_nan(b.get("batch_amount")) or 0.0
    executed += 1
    executed_amount = round(float(b.get("executed_amount") or 0.0) + float(add_amt or 0.0), 2)
    remaining, status = _batch_status(plan, executed, b.get("status"))
    now = datetime.now().isoformat(timespec="seconds")
    with _conn() as conn:
        conn.execute(
            "UPDATE execution_batches SET executed_batches=?, executed_amount=?, last_exec_date=?, "
            "last_exec_price=?, remaining_batches=?, status=?, updated_at=? WHERE id=?",
            (executed, executed_amount, exec_date or datetime.now().strftime("%Y-%m-%d"),
             _none_if_nan(price), remaining, status, now, int(batch_id)),
        )
    return get_batch(batch_id)


def cancel_batch(batch_id: int) -> dict | None:
    b = get_batch(batch_id)
    if not b:
        return None
    now = datetime.now().isoformat(timespec="seconds")
    with _conn() as conn:
        conn.execute(
            "UPDATE execution_batches SET status=?, updated_at=? WHERE id=?",
            (BATCH_CANCELLED, now, int(batch_id)),
        )
    return get_batch(batch_id)


def signal_action_type(signal: dict) -> str | None:
    """把行动清单条目映射为批次 action_type（P0清仓/P1合并/P3减仓/P3加仓/P5止盈/P2补仓/QDII分批）。"""
    pri = signal.get("priority")
    reason = str(signal.get("reason") or "")
    action = str(signal.get("action") or "")
    if pri == "P0":
        return "P0清仓"
    if pri == "P1":
        return "P1合并"
    if pri == "P3":
        # 替代锚触发的 P3 可能是「分批买入」而非减仓，两者批次口径不同
        return "P3加仓" if ("买入" in action or "加仓" in action) else "P3减仓"
    if pri == "P5":
        # 分层溢价回归 / 技术位减仓与盈利止盈区分，便于批次跟踪
        if any(k in reason or k in action for k in ("溢价", "MA50", "低点")):
            return "P5溢价减仓"
        return "P5止盈"
    if pri == "P2":
        if "分批执行" in reason or signal.get("plan_batches"):
            return "QDII分批"
        return "P2补仓"
    return None


def _signal_batch_plan(signal: dict) -> tuple[str, int, float | None] | None:
    atype = signal_action_type(signal)
    if not atype:
        return None
    if atype in ("QDII分批", "P3加仓") and signal.get("plan_batches"):
        plan = int(signal.get("plan_batches") or 1)
        amt = signal.get("batch_amount")
        if amt is None:
            amt = signal.get("suggested_amount")
        return atype, plan, _none_if_nan(amt)
    return atype, 1, _none_if_nan(signal.get("suggested_amount"))


def sync_batches(signals: list[dict], snapshot_date: str = "") -> int:
    """按行动清单自动建批次（幂等）：同 code + action_type 已有记录则不重复建；活动批次更新金额。

    返回本次新建条数。
    """
    created = 0
    for s in signals or []:
        meta = _signal_batch_plan(s)
        if not meta:
            continue
        atype, plan, amt = meta
        code = str(s.get("code") or "").zfill(6)
        name = s.get("name") or code
        note = f"{snapshot_date} 刷新生成：{s.get('action') or ''}".strip("：")
        with _conn() as conn:
            rows = conn.execute(
                "SELECT id, status, plan_batches FROM execution_batches WHERE code=? AND action_type=?",
                (code, atype),
            ).fetchall()
        if rows:
            active = [r for r in rows if r[1] in BATCH_ACTIVE_STATUSES]
            if active:
                now = datetime.now().isoformat(timespec="seconds")
                with _conn() as conn:
                    for bid, _st, p in active:
                        conn.execute(
                            "UPDATE execution_batches SET name=?, plan_batches=?, batch_amount=?, "
                            "remaining_batches=MAX(plan_batches - executed_batches, 0), updated_at=? WHERE id=?",
                            (name, plan, amt, now, int(bid)),
                        )
            continue
        create_batch(code, name, atype, plan_batches=plan, batch_amount=amt, note=note)
        created += 1
    return created


def find_batch(code: str, action_type: str | None) -> dict | None:
    """查找某标的某动作类型的批次记录（优先活动批次，其次最新一条）。"""
    if not action_type:
        return None
    with _conn() as conn:
        cur = conn.execute(
            "SELECT * FROM execution_batches WHERE code=? AND action_type=? ORDER BY id DESC",
            (str(code).zfill(6), action_type),
        )
        rows = cur.fetchall()
        if not rows:
            return None
        cols = [d[0] for d in cur.description]
    recs = [dict(zip(cols, r)) for r in rows]
    for r in recs:
        if r.get("status") in BATCH_ACTIVE_STATUSES:
            return r
    return recs[0]


def batch_status_text(signal: dict) -> str:
    """报告 §4 用：批次状态文案（无记录则「待执行」）。"""
    atype = signal_action_type(signal)
    b = find_batch(signal.get("code") or "", atype) if atype else None
    if not b:
        return "待执行"
    ex = int(b.get("executed_batches") or 0)
    plan = int(b.get("plan_batches") or 0)
    rem = int(b.get("remaining_batches") if b.get("remaining_batches") is not None else max(plan - ex, 0))
    return f"已执行 {ex}/{plan} 批，剩余 {rem} 批（{b.get('status') or BATCH_PENDING}）"


def batch_stats() -> dict:
    """组合体检用：进行中批次统计与累计已执行金额。"""
    df = list_batches()
    if df.empty:
        return {"active_count": 0, "pending_count": 0, "running_count": 0,
                "done_count": 0, "executed_amount": 0.0}
    active = df[df["status"].isin(list(BATCH_ACTIVE_STATUSES))]
    return {
        "active_count": int(len(active)),
        "pending_count": int((df["status"] == BATCH_PENDING).sum()),
        "running_count": int((df["status"] == BATCH_RUNNING).sum()),
        "done_count": int((df["status"] == BATCH_DONE).sum()),
        "executed_amount": float(pd.to_numeric(df.loc[df["status"] != BATCH_CANCELLED, "executed_amount"],
                                               errors="coerce").fillna(0).sum()),
    }


# ---------------------------------------------------------------------------
# Parquet 缓存
# ---------------------------------------------------------------------------
def cache_path(name: str):
    C.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return C.CACHE_DIR / f"{name}.parquet"


def write_cache(df: pd.DataFrame, name: str) -> None:
    try:
        df.to_parquet(cache_path(name), index=False)
    except Exception:
        pass


def read_cache(name: str) -> pd.DataFrame | None:
    p = cache_path(name)
    if not p.exists():
        return None
    try:
        return pd.read_parquet(p)
    except Exception:
        return None


def _none_if_nan(v):
    if v is None:
        return None
    try:
        if pd.isna(v):
            return None
    except Exception:
        pass
    return v


def _py(v):
    """把 numpy / NaN / list 转成 sqlite 可存储的 Python 值。"""
    if isinstance(v, (list, tuple, dict)):
        return json.dumps(v, ensure_ascii=False)
    if v is None:
        return None
    try:
        if pd.isna(v):
            return None
    except Exception:
        pass
    if hasattr(v, "item"):
        return v.item()
    return v
