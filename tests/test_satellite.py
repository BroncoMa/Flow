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


def test_satellite_entry_gate(base_diag):
    """入场门槛重构：成交额为硬门槛；估值+趋势需同时满足（不再三选二）。"""
    # 高估值 + 高成交额 + 强趋势（20日涨幅第一）-> 单边信号，不入场
    rich = _candidate("512480", "半导体ETF", "半导体", pe_pct=95.0, amt=5.0, ret20=30.0, excess=12.0)
    others = [
        _candidate(f"90000{i}", f"其他{i}", "其他", pe_pct=90.0, amt=1.0, ret20=10.0 + i, excess=1.0)
        for i in range(1, 4)
    ]
    res = SAT.evaluate(pd.DataFrame(), pd.DataFrame([rich] + others), 100000.0, [])
    rich_sigs = [s for s in res["signals"] if s["code"] == "512480"]
    assert not any(s["satellite_kind"] == "entry" for s in rich_sigs)
    assert any("单边信号" in s["reason"] for s in rich_sigs)
    assert all(s["suggested_amount"] is None for s in rich_sigs)

    # 低估值 + 低成交额 -> 流动性硬门槛直接拦下
    cheap_illiquid = _candidate("159928", "消费ETF", "消费", pe_pct=10.0, amt=0.05, ret20=10.0, excess=5.0)
    res2 = SAT.evaluate(pd.DataFrame(), pd.DataFrame([cheap_illiquid]), 100000.0, [])
    s2 = [s for s in res2["signals"] if s["code"] == "159928"]
    assert s2 and "流动性不达标" in s2[0]["reason"]
    assert s2[0]["suggested_amount"] is None

    # 低估值 + 充足成交额 + 趋势确认 -> 正常入场
    good = _candidate("159928", "消费ETF", "消费", pe_pct=10.0, amt=1.0, ret20=10.0, excess=5.0)
    res3 = SAT.evaluate(pd.DataFrame(), pd.DataFrame([good]), 100000.0, [])
    s3 = [s for s in res3["signals"] if s["satellite_kind"] == "entry"]
    assert len(s3) == 1 and s3[0]["suggested_amount"] > 0


def test_satellite_entry_cash_budget():
    """入场建议总额不得超过可用现金（不假设未执行的卖出已成交）。"""
    cands = pd.DataFrame([
        _candidate("512660", "军工ETF", "军工", price=1.0),
        _candidate("512480", "半导体ETF", "半导体", price=1.0),
        _candidate("512880", "证券ETF", "证券", price=1.0),
    ])
    cash = 3000.0
    res = SAT.evaluate(pd.DataFrame(), cands, 100000.0, [], cash=cash)
    entries = [s for s in res["signals"] if s["satellite_kind"] == "entry"]
    blocked = [s for s in res["signals"] if s["satellite_kind"] == "entry_blocked_cash"]
    assert entries and sum(s["suggested_amount"] for s in entries) <= cash
    assert blocked and all("可用现金" in s["reason"] for s in blocked)
    assert res["cash_available"] == cash
    assert res["entry_cash_used"] == sum(s["suggested_amount"] for s in entries)


def test_satellite_trend_break_with_profit_half(base_diag):
    """趋势破位但大幅浮盈 -> 止盈半仓锁定收益，而非全仓「止损」且理由写「止盈半仓」。"""
    d = base_diag.copy()
    d["pool_type"] = "core"
    d.loc[d["code"] == "515070", "pool_type"] = "satellite"
    d.loc[d["code"] == "515070", "above_ma20"] = False
    res = SAT.evaluate(d, pd.DataFrame(), TOTAL_ASSETS, [])
    sig = [s for s in res["signals"] if s["code"] == "515070"][0]
    assert "止盈半仓" in sig["action"] and "止损" not in sig["action"]
    assert sig["satellite_kind"] == "exit_profit_trend"
    assert sig["suggested_shares"] == 1600
    assert "锁定收益" in sig["reason"]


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
    assert "## 8. 卫星轮动参考（月度调仓）" in md
    assert "本月卫星轮动参考" in md
    sec4 = md.split("## 4.")[1].split("## 5.")[0]
    assert "[P7]" not in sec4
    sec7 = md.split("## 8.")[1].split("## 9.")[0]
    assert "P7" in sec7
