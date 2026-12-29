"""pytest 固定样例数据与隔离 fixture（不依赖外网/实时接口，不修改生产 SQLite 库）。"""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from etf_monitor import anchors as A  # noqa: E402
from etf_monitor import config as C  # noqa: E402
from etf_monitor import rules as R  # noqa: E402
from etf_monitor import storage as S  # noqa: E402

TOTAL_ASSETS = 182510.95
CASH = 5887.95

# 2026-12-18 快照（13 只持仓）；target 为首次种子值
_RAW = [
    # code, name, price, shares, cost, target, pe, pe_pct, div, prem, dup_code, dup_corr, fee, flags, anchor_ctx
    ("513920", "港股通央企红利ETF", 1.553, 10000, 1.4925, 8.0, None, None, None, None, None, None, 0.60,
     dict(is_dividend=1), dict(div_yield=None)),
    ("511360", "短融ETF海富通", 114.298, 200, 113.481, 12.5, None, None, None, None, None, None, 0.15,
     dict(is_bond=1), {}),
    ("510500", "中证500ETF南方", 6.517, 3300, 6.938, 12.0, 21.26, 61.7, None, None, "159915", 0.952, 0.20,
     {}, {}),
    ("515070", "人工智能ETF华夏", 0.871, 3200, 0.657, 0.0, 33.35, 20.5, None, None, "589000", 0.948, 0.60,
     {}, {}),
    ("561380", "电网设备ETF国泰", 0.582, 5300, 0.863, 0.0, 24.76, 59.1, None, None, None, None, 0.60,
     {}, {}),
    ("510300", "沪深300ETF华泰", 4.078, 3800, 4.337, 0.0, 13.17, 70.9, None, None, "159915", 0.915, 0.20,
     {}, {}),
    ("511130", "30年国债ETF博时", 113.363, 200, 114.867, 0.0, None, None, None, None, None, None, 0.20,
     dict(is_bond=1), dict(cn30y={"value": 1.97, "pct_1y": 2.0, "pct_3y": 18.6})),
    ("589000", "科创综指ETF华夏", 1.235, 4100, 1.243, 0.0, 37.62, 5.4, 0.30, None, "515070", 0.948, 0.20,
     {}, {}),
    ("159513", "纳斯达克100ETF", 1.713, 13800, 1.600, 10.0, None, None, None, 12.51, "159866", 0.906, 1.00,
     dict(is_qdii=1), dict(premium_rate=12.51)),
    ("159915", "创业板ETF易方达", 2.352, 3300, 2.863, 8.0, 52.15, 45.9, None, None, "510500", 0.952, 0.20,
     {}, {}),
    ("518680", "金ETF富国", 7.891, 2558, 8.257, 11.0, None, None, None, None, None, None, 0.50,
     dict(is_commodity=1), dict(gold={"price": 3663.0, "date": "2026-12-18", "pct_3y": 55.0})),
    ("159866", "日经ETF工银", 1.508, 4000, 1.281, 0.0, None, None, None, 2.31, "159513", 0.906, 0.25,
     dict(is_qdii=1), dict(premium_rate=2.31)),
    ("159920", "恒生ETF华夏", 1.295, 7300, 1.439, 0.0, None, None, None, -0.32, None, None, 0.50,
     dict(is_qdii=1), dict(premium_rate=-0.32)),
]


def build_diag() -> pd.DataFrame:
    """按生产规则（classify + anchors）组装 13 只固定样例诊断表。"""
    rows = []
    for (code, name, price, shares, cost, target, pe, pe_pct, div, prem, dup_code, dup_corr,
         fee, flags, actx) in _RAW:
        mv = round(price * shares, 2)
        cur_w = round(mv / TOTAL_ASSETS * 100.0, 2)
        dev = round(cur_w - target, 2)
        pnl_amount = round((price - cost) * shares, 2)
        pnl_pct = round((price / cost - 1.0) * 100.0, 2)
        stop_loss, stop_soft = R.stop_verdict(pnl_pct, cur_w, pe_pct, None, None)
        row = {
            "date": "2026-12-18", "code": code, "name": name, "type": C.TYPE_UNCLASSIFIED,
            "price": price, "shares": shares, "cost_price": cost,
            "market_value": mv, "current_weight": cur_w, "target_weight": target, "deviation": dev,
            "pe": pe, "pe_pct": pe_pct, "dividend_yield": div,
            "premium_rate": prem, "premium_grade": None,
            "pnl_amount": pnl_amount, "pnl_pct": pnl_pct,
            "stop_loss": stop_loss, "stop_soft": stop_soft,
            "dup_code": dup_code, "dup_corr": dup_corr, "fee_rate": fee,
            "anchor_name": None, "anchor_value": None, "anchor_judge": None, "anchor_state": None,
            "anchor_priority": None, "anchor_action": None, "anchor_reason": None,
            "rsi6": None, "status_tag": "", "tags": [],
            "data_date": "2026-12-18", "notes": "", "pool_type": "core",
            "is_dividend": 0, "is_qdii": 0, "is_bond": 0, "is_commodity": 0,
        }
        row.update(flags)
        status, tags = R.classify(row)
        row["status_tag"], row["tags"] = status, tags
        anc = A.evaluate(code, actx)
        if anc:
            for k in ("anchor_name", "anchor_value", "anchor_judge", "anchor_state",
                      "anchor_priority", "anchor_action", "anchor_reason"):
                row[k] = anc.get(k)
            # 与生产口径一致：status_tag 保留 classify() 语义，不被 anchor_tag 覆盖
            row["tags"] = [t for t in tags if t != anc.get("anchor_tag")]
        rows.append(row)
    return pd.DataFrame(rows)


@pytest.fixture()
def base_diag() -> pd.DataFrame:
    return build_diag()


@pytest.fixture()
def tmp_db(tmp_path, monkeypatch):
    """把 storage/config 路径指向临时目录并初始化空库，避免触碰生产 data/etf_monitor.db。"""
    monkeypatch.setattr(C, "DATA_DIR", tmp_path)
    monkeypatch.setattr(C, "DB_PATH", tmp_path / "etf_monitor.db")
    monkeypatch.setattr(C, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(C, "EXPORT_DIR", tmp_path / "exports")
    S.init_db()
    return tmp_path
