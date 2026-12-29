"""规则引擎测试：P0 止损、P1 保护/止盈、目标权重再平衡、RSI、质量门槛。"""

from __future__ import annotations

import pandas as pd

from etf_monitor import metrics as M
from etf_monitor import quality as Q
from etf_monitor import rules as R
from tests.conftest import CASH, TOTAL_ASSETS


def _by_code(signals: list[dict]) -> dict[str, dict]:
    return {s["code"]: s for s in signals}


def test_stop_loss_double_condition(base_diag):
    """561380 电网（-32.56%、权重 1.69%、PE分位 59.1%）→ 估值合理，不机械止损，降级 P4 观察。"""
    sigs = _by_code(R.build_signals(base_diag, CASH, TOTAL_ASSETS, True, True, rebalance_window=True))
    s = sigs["561380"]
    assert s["priority"] == "P4"
    assert "不机械止损" in s["reason"]
    assert "清仓" not in s["action"]
    # 双条件判定：估值偏低 -> soft；估值偏高 -> P0
    assert R.stop_verdict(-32.56, 1.69, 59.1, None, None) == (0, 1)
    assert R.stop_verdict(-32.56, 1.69, 85.0, None, None) == (1, 0)
    # 趋势破位（跌破20日均线且 RSI6<40）同样触发 P0
    assert R.stop_verdict(-32.56, 1.69, 59.1, False, 32.0) == (1, 0)
    # 未达亏损/权重条件不触发
    assert R.stop_verdict(-10.0, 1.69, 90.0, None, None) == (0, 0)
    assert R.stop_verdict(-32.56, 5.0, 90.0, None, None) == (0, 0)
    # 显式 stop_loss=1（估值偏高确认）仍出 P0
    d = base_diag.copy()
    d.loc[d["code"] == "561380", "stop_loss"] = 1
    d.loc[d["code"] == "561380", "stop_soft"] = 0
    s2 = _by_code(R.build_signals(d, CASH, TOTAL_ASSETS, True, True, rebalance_window=True))["561380"]
    assert s2["priority"] == "P0"
    assert "清仓" in s2["action"] and "止损" in s2["reason"]


def test_duplicate_protect(base_diag):
    """159915 与 510500/510300 相关性>0.9 → 159915 不得出 P1（人工保护+角色保护）。"""
    sigs = _by_code(R.build_signals(base_diag, CASH, TOTAL_ASSETS, True, True, rebalance_window=True))
    assert sigs["159915"]["priority"] != "P1"
    assert sigs["159915"]["priority"] == "P6"
    assert "保护" in sigs["159915"]["reason"]
    assert sigs["510500"]["priority"] != "P1"
    assert sigs["510300"]["priority"] != "P1"


def test_profit_take_p5(base_diag):
    """515070 AI（+32.57%）与 589000 相关性>0.9 → P5 止盈减半，不出 P1 清仓。"""
    sigs = _by_code(R.build_signals(base_diag, CASH, TOTAL_ASSETS, True, True, rebalance_window=True))
    s = sigs["515070"]
    assert s["priority"] == "P5"
    assert "止盈减半" in s["action"]
    assert "盈利止盈优先" in s["reason"]
    assert s["priority"] != "P1"
    # 止盈半仓 = 1600 份
    assert s["suggested_shares"] == 1600


def test_target_weight(base_diag):
    """目标权重非空：偏离>5pp 必出 P2/P3；目标 0% 的 P3 输出清仓而非减半。"""
    sigs = _by_code(R.build_signals(base_diag, CASH, TOTAL_ASSETS, True, True, rebalance_window=True))
    # 目标 0% 的超配品种 → P3 清仓
    for code in ("511130", "510300", "159920"):
        s = sigs[code]
        assert s["priority"] == "P3"
        assert "清仓" in s["action"]
        assert "目标权重 0%" in s["action"]
        assert "减半" not in s["action"]
    # 构造低配 >5pp → 必须出 P2 补仓（159915 已纳入成长宽基框架，补足框架三条件字段使其通过闸门）
    d = base_diag.copy()
    d.loc[d["code"] == "159915", "target_weight"] = 20.0
    d.loc[d["code"] == "159915", "deviation"] = round(
        float(d.loc[d["code"] == "159915", "current_weight"].iloc[0]) - 20.0, 2
    )
    for k, v in {
        "flow_1d_wan": 100000.0, "flow_5d_wan": 1000000.0, "flow_20d_wan": 2000000.0,
        "nav": 2.352, "nav_ma20": 2.30, "nav_ma20_slope_pct": 0.10,
        "rsi14": 45.0, "rsi14_prev": 38.0, "rsi14_recent_min": 33.0,
    }.items():
        d.loc[d["code"] == "159915", k] = v
    sigs2 = _by_code(R.build_signals(d, CASH, TOTAL_ASSETS, True, True, rebalance_window=True))
    s2 = sigs2["159915"]
    assert s2["priority"] == "P2"
    assert "补仓" in s2["action"]
    assert s2["suggested_amount"] and s2["suggested_amount"] > 0
    # 目标权重全 0 时不产生 P2/P3（旧行为兼容）
    d0 = base_diag.copy()
    d0["target_weight"] = 0.0
    sigs0 = R.build_signals(d0, CASH, TOTAL_ASSETS, True, False, rebalance_window=False)
    assert not any(s["priority"] in ("P2", "P3") for s in sigs0)


def test_rsi():
    """RSI6>80 标黄、>90 标红，且不生成卖出信号。"""
    up = pd.Series([10 + i for i in range(30)], dtype=float)
    down = pd.Series([40 - i for i in range(30)], dtype=float)
    rsi_up = M.rsi(up, 6)
    rsi_down = M.rsi(down, 6)
    assert rsi_up is not None and rsi_up > 90
    assert rsi_down is not None and rsi_down < 10
    assert M.rsi_zone(rsi_up) == "red"
    assert M.rsi_zone(85.0) == "yellow"
    assert M.rsi_zone(70.0) is None
    assert M.rsi_zone(None) is None
    # 高 RSI 不生成卖出指令
    diag = pd.DataFrame([{
        "code": "510300", "name": "沪深300ETF", "price": 4.0, "shares": 1000,
        "market_value": 4000, "current_weight": 2.0, "target_weight": 2.0, "deviation": 0.0,
        "pnl_pct": 5.0, "rsi6": 95.0, "status_tag": "合理", "tags": [], "stop_loss": 0,
        "is_qdii": 0, "is_dividend": 0, "is_bond": 0, "is_commodity": 0,
    }])
    sigs = R.build_signals(diag, 1000.0, 100000.0, True, True)
    for s in sigs:
        assert "卖" not in (s.get("action") or "")
        assert "止盈" not in (s.get("action") or "")


def test_quality():
    """规模<2亿警示；TE>0.5% 不达标；589000 新基金备注参考有限。"""
    q_small = Q.evaluate(1.5, 5.0, 0.1)
    assert q_small["quality_grade"] == "不达标"
    assert "偏小" in q_small["quality_note"] or "不达标" in q_small["quality_note"]
    q_te = Q.evaluate(50.0, 2.0, 0.729)
    assert q_te["quality_grade"] == "不达标"
    assert "跟踪误差" in q_te["quality_note"]
    q_ok = Q.evaluate(100.0, 2.0, 0.15)
    assert q_ok["quality_grade"] == "优质"
    # 589000：约 1.8 年 / 441 个交易日，TE 不达标 → 新基金备注
    note = Q.new_fund_note(0.729, "不达标", "2025-02-26", "2026-12-18", 441)
    assert note is not None and "新基金" in note and "参考意义有限" in note
    # 数据窗口足够长则不提示
    assert Q.new_fund_note(0.729, "不达标", "2020-01-01", "2026-12-18", 1500) is None
    # TE 合格也不提示
    assert Q.new_fund_note(0.3, "优质", "2025-02-26", "2026-12-18", 441) is None


def test_fee_drag():
    """费率长期损耗：fee=0.60% 相对 0.15% 基准 10 年多损耗约 4.4%；0.20% 不提示。"""
    drag = Q.fee_drag_pct(0.60)
    assert drag is not None and abs(drag - 4.35) < 0.05
    assert Q.fee_drag_note(0.60) == "年费率0.60%，持有10年相对0.15%基准多损耗约4.4%"
    assert Q.fee_drag_note(1.00) is not None and "多损耗" in Q.fee_drag_note(1.00)
    assert Q.fee_drag_note(0.20) is None
    assert Q.fee_drag_note(0.25) is None
    assert Q.fee_drag_note(None) is None


def test_liquidity_tip(base_diag):
    """流动性差 ETF 拆分多日提示：带金额建议时追加；无金额（P6）不追加。"""
    d = base_diag.copy()
    d["avg_amount_20d"] = d["code"].map({"561380": 0.326, "513920": 0.740, "515070": 1.018})
    # 561380 止损确认（P0 带金额）才可能触发流动性提示
    d.loc[d["code"] == "561380", "stop_loss"] = 1
    d.loc[d["code"] == "561380", "stop_soft"] = 0
    # 511130 P3 清仓带金额，且成交额 <0.2 亿 -> 拆分多日
    d.loc[d["code"] == "511130", "avg_amount_20d"] = 0.15
    sigs = _by_code(R.build_signals(d, CASH, TOTAL_ASSETS, True, True, rebalance_window=True))
    assert "分2~3日执行" in sigs["561380"]["reason"]
    assert "拆分多日交易" in sigs["511130"]["reason"]
    assert "日均成交额" not in sigs["513920"]["reason"]  # P6 无金额建议，不追加
    assert "日均成交额" not in sigs["515070"]["reason"]  # 1.02亿 > 0.5亿，不触发
    assert "拆分多日交易" in (R.liquidity_tip(0.15) or "")
    assert R.liquidity_tip(0.20) == "日均成交额 0.20亿，建议分2~3日执行"
    assert R.liquidity_tip(0.74) is None
    assert R.liquidity_tip(None) is None


def test_tracking_difference():
    """跟踪差异 = mean(ETF日收益率 − 指数日收益率) × 250；数据不足返回 None。"""
    dates = pd.date_range("2026-01-01", periods=30, freq="B")
    idx_close = pd.Series([100.0 * (1.01 ** i) for i in range(30)], index=dates)
    etf_growth = pd.Series([0.011] * 30, index=dates)  # ETF 日收益率（小数）
    td = M.calc_tracking_difference(etf_growth, idx_close)
    assert td is not None and abs(td - 25.0) < 0.01
    assert M.calc_tracking_difference(etf_growth.head(5), idx_close.head(5)) is None
    assert M.calc_tracking_difference(None, idx_close) is None
