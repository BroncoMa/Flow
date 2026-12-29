"""518680 商品 ETF 买卖点框架单测（全离线）。"""

from __future__ import annotations

import pandas as pd
import pytest

from etf_monitor import anchors as A
from etf_monitor import metrics as M
from etf_monitor import pipeline as PL
from etf_monitor import report as RP
from etf_monitor import rules as R
from etf_monitor import rules_config as RC


def _au_series(changes: list[float], volumes: list[float] | None = None, base: float = 780.0) -> pd.DataFrame:
    """构造 AU0 日线：changes 为逐日涨跌幅（%），volumes 为成交量。"""
    dates = pd.bdate_range(end="2026-12-25", periods=len(changes))
    close = [base]
    for c in changes[1:]:
        close.append(close[-1] * (1.0 + c / 100.0))
    vol = volumes if volumes is not None else [100000.0] * len(changes)
    return pd.DataFrame({
        "date": dates, "open": [c * 0.999 for c in close],
        "close": close, "volume": vol,
    })


def test_gold_stabilize_signal_detects_bullish_confirm():
    # 前 25 日横盘，最后 3 日不创新低且末日 +1.5% 阳线
    chg = [0.0] * 25 + [0.1, 0.2, 1.5]
    sig = M.gold_stabilize_signal(_au_series(chg, [100000.0] * 27 + [150000.0]))
    assert sig["sufficient"] is True
    assert sig["no_new_low"] is True
    assert sig["bullish_confirm"] is True
    assert sig["stabilized"] is True
    assert sig["volume_ratio"] == pytest.approx(1.5)
    assert sig["big_drop_volume"] is False


def test_gold_stabilize_signal_rejects_new_low_and_small_up():
    chg = [0.0] * 25 + [0.2, 0.1, 0.8]
    sig = M.gold_stabilize_signal(_au_series(chg))
    assert sig["no_new_low"] is True      # 最近3日确实未破前低
    assert sig["bullish_confirm"] is False  # 涨幅 0.8% ≤ 1%
    assert sig["stabilized"] is False
    # 末日创新低
    chg2 = [0.0] * 25 + [0.1, 0.2, -2.5]
    sig2 = M.gold_stabilize_signal(_au_series(chg2))
    assert sig2["no_new_low"] is False
    assert sig2["big_drop"] is True


def test_gold_stabilize_signal_big_drop_volume_and_no_volume():
    chg = [0.0] * 25 + [0.1, 0.1, -2.3]
    vol = [100000.0] * 27 + [200000.0]
    sig = M.gold_stabilize_signal(_au_series(chg, vol))
    assert sig["big_drop"] is True
    assert sig["volume_ok"] is True
    assert sig["big_drop_volume"] is True
    # 无成交量列时不推断放量
    df = _au_series(chg).drop(columns=["volume"])
    sig2 = M.gold_stabilize_signal(df)
    assert sig2["big_drop"] is True
    assert sig2["volume_ok"] is None
    assert sig2["big_drop_volume"] is False
    # 数据不足
    assert M.gold_stabilize_signal(_au_series([0.0, 1.0]))["sufficient"] is False


def _buy_row(**overrides) -> dict:
    row = {
        "code": "518680", "name": "金ETF富国", "is_qdii": 0, "is_commodity": 1,
        "premium_rate": -0.10, "nav": 7.88, "nav_ma20": 7.85, "nav_ma20_slope_pct": 0.2,
        "au_stabilized": True, "au_no_new_low_3d": True, "au_bullish_confirm": True,
        "au_daily_chg_pct": 1.2, "au_volume_ratio": 1.3, "au_big_drop_volume": False,
        "price": 7.87, "ma50": 8.18, "low_60d": 7.517, "volume_ratio_20d": 1.0,
        "shares": 0.0, "current_weight": 4.0, "target_weight": 11.0, "deviation": -7.0,
        "status_tag": "规则待定", "market_value": 8000.0,
    }
    row.update(overrides)
    return row


@pytest.mark.parametrize("field,value,keyword", [
    ("premium_rate", 0.8, "溢价"),
    ("nav", 7.80, "未站上净值MA20"),
    ("nav_ma20_slope_pct", 1.2, "未走平"),
    ("au_stabilized", False, "金价未企稳"),
    ("au_stabilized", None, "缺失"),
    ("premium_rate", None, "缺失"),
])
def test_commodity_buy_gate_blocks_any_missing_condition(field, value, keyword):
    ok, reason = R.commodity_buy_gate_verdict(_buy_row(**{field: value}))
    assert ok is False
    assert keyword in reason


def test_commodity_buy_gate_all_pass():
    ok, reason = R.commodity_buy_gate_verdict(_buy_row(premium_rate=-0.3))
    assert ok is True
    assert "买入三条件确认" in reason


def test_commodity_exit_verdict_ma50_resistance():
    # 反弹至 MA50 ±1% 且未放量 -> 减半
    row = _buy_row(price=8.12, ma50=8.18, volume_ratio_20d=0.9, shares=2558.0)
    act, reason = R.commodity_exit_verdict(row)
    assert "减半" in act and "MA50阻力" in act
    assert "未放量突破" in reason
    # 放量突破 -> 不触发该条
    assert R.commodity_exit_verdict(_buy_row(**{**row, "volume_ratio_20d": 1.5})) is None


def test_commodity_exit_verdict_low_break_and_gold_drop():
    row = _buy_row(price=7.48, low_60d=7.517, shares=2558.0)
    act, reason = R.commodity_exit_verdict(row)
    assert "跌破近60日低点" in act and "7.517" in reason

    row2 = _buy_row(au_big_drop_volume=True, au_daily_chg_pct=-2.6, au_volume_ratio=1.8, shares=2558.0)
    act2, reason2 = R.commodity_exit_verdict(row2)
    assert "金价放量下跌" in act2 and "-2.60%" in reason2
    # 无持仓不出场
    assert R.commodity_exit_verdict(_buy_row(**{**row2, "shares": 0.0})) is None


def test_build_signals_buy_gate_and_exit_integration():
    # 低配且三条件达标 -> P2 补仓
    diag = pd.DataFrame([_buy_row()])
    sigs = R.build_signals(diag, cash=50000.0, total_assets=182510.0, has_holdings=True, has_targets=True)
    assert sigs[0]["priority"] == "P2" and "买入三条件确认" in sigs[0]["reason"]

    # 低配但净值未站上MA20 -> P4 暂停买入
    diag2 = pd.DataFrame([_buy_row(nav=7.77)])
    sigs2 = R.build_signals(diag2, cash=50000.0, total_assets=182510.0, has_holdings=True, has_targets=True)
    assert sigs2[0]["priority"] == "P4" and "暂停买入" in sigs2[0]["action"]
    assert "未站上净值MA20" in sigs2[0]["reason"]

    # 持仓且跌破前低 -> P5 减仓（即使处于低配状态，风险控制优先于补仓）
    diag3 = pd.DataFrame([_buy_row(price=7.48, shares=2558.0, current_weight=10.88,
                                   target_weight=11.0, deviation=-0.12, market_value=19100.0)])
    sigs3 = R.build_signals(diag3, cash=10643.0, total_assets=182510.0, has_holdings=True, has_targets=True)
    assert sigs3[0]["priority"] == "P5" and "跌破近60日低点" in sigs3[0]["action"]


def test_pipeline_injects_commodity_fields_and_report_section(monkeypatch, tmp_db):
    from tests.test_pipeline_integration import FakeDS, _holdings, _instruments

    class GoldDS(FakeDS):
        def fetch_etf_list(self):
            df = super().fetch_etf_list()
            extra = pd.DataFrame([("518680", "金ETF富国", "其他", 7.765, 7.773, "2026-12-25")],
                                 columns=["code", "name", "fund_type", "price", "nav", "nav_date"])
            return pd.concat([df, extra], ignore_index=True)

        def fetch_etf_hist(self, code):
            if code == "518680":
                # 中期下行：120 日从 8.30 缓跌到 7.765，MA50≈7.875（价格距MA50>1%），前低=7.765
                dates = pd.bdate_range(end="2026-12-25", periods=120)
                close = [7.765 + 0.0045 * (119 - i) for i in range(120)]
                return pd.DataFrame({
                    "date": dates, "open": close, "high": [c * 1.005 for c in close],
                    "low": [c * 0.995 for c in close], "close": close,
                    "volume": [1_000_000.0] * 120,
                })
            return super().fetch_etf_hist(code)

        def fetch_gold(self):
            return {
                "price": 3619.0, "date": "2026-12-28", "pct_3y": 56.9,
                "au_date": "2026-12-25", "au_price": 781.72,
                "au_daily_chg_pct": -0.85, "au_volume_ratio": 0.81,
                "au_no_new_low_3d": True, "au_bullish_confirm": False,
                "au_stabilized": False, "au_big_drop": False, "au_big_drop_volume": False,
            }

    monkeypatch.setattr(PL, "DataSource", lambda: GoldDS())
    inst = pd.concat([_instruments(), pd.DataFrame([{
        "code": "518680", "name": "金ETF富国", "type": "unclassified",
        "target_weight": 11.0, "index_code": "", "is_dividend": 0,
        "is_qdii": 0, "is_bond": 0, "is_commodity": 1,
        "dividend_yield_override": None, "grid_up_pct": None, "grid_down_pct": None,
        "pool_type": "core",
    }])], ignore_index=True)
    hold = pd.concat([_holdings(), pd.DataFrame([{
        "code": "518680", "shares": 2558.0, "cost_price": 8.257,
    }])], ignore_index=True)
    res = PL.run_refresh(
        ["159513", "159866", "513920", "510500", "518680"],
        inst, hold, 182510.0, 10643.0, refreshed_on="2026-12-28",
    )
    d = res.diag.set_index("code")
    assert d.loc["518680", "premium_rate"] == pytest.approx((7.765 / 7.773 - 1.0) * 100.0, abs=0.01)
    assert d.loc["518680", "premium_basis"] == "nav_lag"
    assert d.loc["518680", "au_stabilized"] == 0
    notes = str(d.loc["518680", "notes"])
    assert "买点待" in notes and "卖点盯" in notes and "AU0" in notes
    assert "AU0" in str(d.loc["518680", "anchor_judge"])
    sig = [s for s in res.signals if s["code"] == "518680"][0]
    assert sig["priority"] == "P6"  # 当前未触发任何买/卖点，观望

    monkeypatch.setattr(RP.S, "get_config", lambda *a, **k: None)
    monkeypatch.setattr(RP.S, "batch_stats", lambda: {
        "active_count": 0, "pending_count": 0, "running_count": 0,
        "done_count": 0, "executed_amount": 0.0,
    })
    md = RP.build_markdown(res.diag, res.signals, 182510.0, 10643.0)
    assert "### 6.3 商品 ETF 买卖点框架（518680 金 ETF）" in md
    assert "①溢价≤0.5%" in md and "②站上且走平" in md and "③金价企稳" in md
