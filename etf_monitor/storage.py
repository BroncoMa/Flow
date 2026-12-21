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
    quality_grade TEXT,
    quality_note TEXT,
    fee_rate REAL,
    stop_loss INTEGER,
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
"""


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
            ("quality_grade", "TEXT"), ("quality_note", "TEXT"),
            ("rsi6", "REAL"), ("premium_grade", "TEXT"),
            ("fee_rate", "REAL"), ("stop_loss", "INTEGER"),
            ("grid_up_pct", "REAL"), ("grid_down_pct", "REAL"),
        ):
            if col not in cols:
                conn.execute(f"ALTER TABLE snapshots ADD COLUMN {col} {typ}")
        icols = {r[1] for r in conn.execute("PRAGMA table_info(instruments)").fetchall()}
        for col, typ in (("dividend_yield_override", "REAL"), ("grid_up_pct", "REAL"), ("grid_down_pct", "REAL")):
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
            "grid_up_pct, grid_down_pct "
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
                "grid_up_pct, grid_down_pct, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(code) DO UPDATE SET name=excluded.name, type=excluded.type, "
                "target_weight=excluded.target_weight, index_code=excluded.index_code, "
                "is_dividend=excluded.is_dividend, is_qdii=excluded.is_qdii, "
                "is_bond=excluded.is_bond, is_commodity=excluded.is_commodity, "
                "dividend_yield_override=excluded.dividend_yield_override, "
                "grid_up_pct=excluded.grid_up_pct, grid_down_pct=excluded.grid_down_pct, "
                "updated_at=excluded.updated_at",
                (
                    r["code"], r.get("name"), r.get("type", C.TYPE_UNCLASSIFIED),
                    float(r.get("target_weight") or 0), r.get("index_code") or "",
                    int(r.get("is_dividend") or 0), int(r.get("is_qdii") or 0),
                    int(r.get("is_bond") or 0), int(r.get("is_commodity") or 0),
                    _none_if_nan(r.get("dividend_yield_override")),
                    _none_if_nan(r.get("grid_up_pct")), _none_if_nan(r.get("grid_down_pct")), now,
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
        "date", "code", "name", "type", "index_code", "price", "nav", "nav_date", "shares",
        "cost_price", "market_value", "current_weight", "target_weight", "deviation",
        "pe", "pe_pct", "pe_window", "pb", "pb_pct", "pb_window", "dividend_yield",
        "erp", "erp_pct", "max_drawdown_250d", "rsi6", "corr_60d", "corr_250d", "dup_code", "dup_corr",
        "premium_rate", "premium_grade", "pnl_amount", "pnl_pct",
        "anchor_name", "anchor_value", "anchor_judge", "anchor_state",
        "anchor_priority", "anchor_action", "anchor_reason",
        "fund_scale", "avg_amount_20d", "tracking_error", "quality_grade", "quality_note",
        "fee_rate", "stop_loss", "grid_up_pct", "grid_down_pct",
        "status_tag", "tags", "data_date", "valuation_date", "notes",
        "is_dividend", "is_qdii", "is_bond", "is_commodity",
    ]
    df = diag.copy()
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
