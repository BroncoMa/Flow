"""卫星轮动参考（P7）测试：止盈半仓、入场条件、仓位上限、§7 报告隔离。"""

from __future__ import annotations

import pandas as pd

from etf_monitor import report as RP
from etf_monitor import rules as R
from etf_monitor import satellite as SAT
from etf_monitor import storage as S
from tests.conftest import CASH, TOTAL_ASSETS


def _candidate(code, name, industry, pe_pct=20.0, amt=1.0, ret20=5.0, excess=3.0, price=1.0, above=True):
    return {
        "code": code, "name": name, "price": price, "shares": 0, "market_value": 0,
        "current_weight": 0, "pnl_pct": None, "pe_pct": pe_pct, "pb_pct": None,
        "avg_amount_20d": amt, "ret_20d": ret20, "ret_60d": 8.0, "excess_60d": excess,
        "above_ma20": above, "pool_type": "satellite",
    }


def test_satellite_exit_profit_half(base_diag):
    """515070 标 satellite 且浮盈 +32.6% > 20% -> P7 止盈半仓 1600 份；总仓/单行业统计正确。"""
    d = base_diag.copy()
    d["pool_type"] = "core"
    d.loc[d["code"] == "515070", "pool_type"] = "satellite"
    res = SAT.evaluate(d, pd.DataFrame(), TOTAL_ASSETS, [])
    assert res["enabled"] is True
    assert abs(res["total_weight_pct"] - 1.53) < 0.05
    assert res["total_limit_pct"] == 15.0
    sig = [s for s in res["signals"] if s["code"] == "515070"][0]
    assert sig["priority"] == "P7"
    assert "止盈半仓" in sig["action"]
    assert sig["suggested_shares"] == 1600
    # 每只卫星标的最多一条 P7
    assert len([s for s in res["signals"] if s["code"] == "515070"]) == 1


def test_satellite_candidate_and_limit(base_diag):
    """入场需满足2条；卫星总仓≤15%、单行业≤5%；超限输出暂缓入场不新增买入。"""
    cands = pd.DataFrame([
        _candidate("159928", "消费ETF", "消费"),
        _candidate("512170", "医疗ETF", "医疗"),
        _candidate("512480", "半导体ETF", "半导体"),
        _candidate("512880", "证券ETF", "证券"),
        _candidate("512800", "银行ETF", "银行", pe_pct=90.0, amt=0.1, excess=-2.0, ret20=-3.0),  # 仅0条
    ])
    res = SAT.evaluate(pd.DataFrame(), cands, 100000.0, [])
    entry = [s for s in res["signals"] if s["satellite_kind"] == "entry"]
    blocked = [s for s in res["signals"] if s["satellite_kind"] == "entry_blocked"]
    assert len(entry) >= 1
    assert all(s["suggested_amount"] <= 5000.0 + 1e-6 for s in entry)  # 单行业上限 5%
    assert sum(s["suggested_amount"] for s in entry) <= 15000.0 + 1e-6  # 卫星总仓上限 15%
    assert len(blocked) >= 1
    assert all(s["suggested_amount"] is None for s in blocked)
    # 条件不足（0条）不产生 P7
    assert not any(s["code"] == "512800" for s in res["signals"])
    # 缺失提示
    res2 = SAT.evaluate(pd.DataFrame(), pd.DataFrame([
        _candidate("999999", "缺数据ETF", "其他", pe_pct=None, amt=None, ret20=None, excess=None)
    ]), 100000.0, [])
    assert res2["missing_notes"] and "数据缺失，不据此推断" in res2["missing_notes"][0]


def test_report_section7_and_core_isolated(base_diag, tmp_db):
    """报告 §7 出现且 P7 不混入 §4；核心仓 P0–P6 输出不变。"""
    sigs = R.build_signals(base_diag, CASH, TOTAL_ASSETS, True, True, rebalance_window=True)
    assert all(s["priority"] != "P7" for s in sigs)
    d = base_diag.copy()
    d["pool_type"] = "core"
    d.loc[d["code"] == "515070", "pool_type"] = "satellite"
    sat = SAT.evaluate(d, pd.DataFrame(), TOTAL_ASSETS, [])
    S.set_config("satellite_rotation", sat)
    md = RP.build_markdown(base_diag, sigs, TOTAL_ASSETS, CASH, [])
    assert "## 7. 卫星轮动参考（月度调仓）" in md
    assert "本月卫星轮动参考" in md
    sec4 = md.split("## 4.")[1].split("## 5.")[0]
    assert "[P7]" not in sec4
    sec7 = md.split("## 7.")[1]
    assert "[P7]" in sec7
