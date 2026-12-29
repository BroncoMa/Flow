"""511360 类现金 ETF（短融）现金管理框架单测（全离线）。"""

from __future__ import annotations

import pandas as pd
import pytest

from etf_monitor import metrics as M
from etf_monitor import pipeline as PL
from etf_monitor import report as RP
from etf_monitor import rules as R


def _nav_series(n: int = 300, daily_pct: float = 0.005, end: str = "2026-12-25") -> pd.Series:
    """构造类现金净值序列：每日近似固定涨幅（%）。"""
    dates = pd.bdate_range(end=end, periods=n)
    vals = [100.0]
    for _ in range(n - 1):
        vals.append(vals[-1] * (1.0 + daily_pct / 100.0))
    return pd.Series(vals, index=dates)


def test_cash_yield_signals_annualized_and_spread():
    s = _nav_series(300, 0.005)
    sig = M.cash_yield_signals(s, repo_rate=1.30)
    assert sig["sufficient"] is True
    # 每日固定 +0.005%：任意窗口年化均等于 (1.00005^250 - 1) × 100
    exp_ann = (1.00005 ** 250 - 1) * 100
    assert sig["yield_short_ann"] == pytest.approx(exp_ann, rel=1e-3)
    assert sig["yield_long_ann"] == pytest.approx(exp_ann, rel=1e-3)
    assert sig["yield_year_ann"] == pytest.approx(exp_ann, rel=1e-3)
    assert sig["repo_rate"] == pytest.approx(1.30)
    assert sig["carry_spread_bp"] == pytest.approx((sig["yield_short_ann"] - 1.30) * 100, abs=0.1)
    assert sig["credit_shock"] is False


def test_cash_yield_signals_credit_shock():
    s = _nav_series(300, 0.005)
    # 倒数第 2 日单日 -0.25% 冲击，次日恢复
    s = s.copy()
    s.iloc[-2] = s.iloc[-2] * (1.0 - 0.0025)
    sig = M.cash_yield_signals(s, repo_rate=1.3)
    assert sig["worst_day_pct"] is not None and sig["worst_day_pct"] <= -0.20
    assert sig["credit_shock"] is True
    assert sig["worst_day_date"] == s.index[-2].strftime("%Y-%m-%d")


def test_cash_yield_signals_missing_inputs():
    assert M.cash_yield_signals(None)["sufficient"] is False
    short = _nav_series(5, 0.005)
    assert M.cash_yield_signals(short)["sufficient"] is False


def _row(**overrides) -> dict:
    row = {
        "code": "511360", "name": "短融ETF海富通", "is_bond": 1, "pool_type": "cash",
        "premium_rate": 0.00, "nav": 114.3351, "price": 114.331,
        "cash_yield_short_ann": 1.42, "cash_yield_long_ann": 1.37, "cash_yield_year_ann": 1.43,
        "cash_repo_rate": 1.34, "cash_repo_spread_bp": 8.0,
        "cash_worst_day_pct": -0.03, "cash_worst_day_date": "2026-06-18",
        "cash_credit_shock": 0,
        "shares": 200.0, "current_weight": 12.53, "target_weight": 12.5, "deviation": 0.03,
        "status_tag": "现金管理", "market_value": 22866.2,
        "anchor_name": "现金管理（不估值）", "anchor_judge": "不估值，仅参与仓位/现金比例计算",
        "anchor_priority": "P6", "anchor_action": "持有",
        "avg_amount_20d": 450.0,
    }
    row.update(overrides)
    return row


@pytest.mark.parametrize("field,value,keyword", [
    ("premium_rate", 0.05, "溢价"),
    ("premium_rate", None, "缺失"),
    ("cash_repo_spread_bp", -45.0, "carry 劣于回购基准"),
])
def test_cash_buy_gate_blocks(field, value, keyword):
    ok, reason = R.cash_buy_gate_verdict(_row(**{field: value}))
    assert ok is False
    assert keyword in reason


def test_cash_buy_gate_pass_and_discount_window():
    ok, reason = R.cash_buy_gate_verdict(_row())
    assert ok is True and "无溢价损耗" in reason and "FDR007" in reason
    ok2, reason2 = R.cash_buy_gate_verdict(_row(premium_rate=-0.06))
    assert ok2 is True and "折价套利" in reason2 and "一级赎回" in reason2


def test_cash_exit_verdict_premium_shock_and_discount_hold():
    act, reason = R.cash_exit_verdict(_row(premium_rate=0.06))
    assert "溢价窗口" in act and "新股申购" in reason and "+0.05%" in reason
    act2, reason2 = R.cash_exit_verdict(_row(cash_credit_shock=1, cash_worst_day_pct=-0.25,
                                              cash_worst_day_date="2026-11-20"))
    assert "信用/流动性冲击" in act2 and "-0.25%" in reason2
    # 折价扩大不恐慌卖出
    assert R.cash_exit_verdict(_row(premium_rate=-0.06)) is None
    # 无持仓不出场
    assert R.cash_exit_verdict(_row(premium_rate=0.06, shares=0.0)) is None


def test_cash_status_note_discount_and_carry():
    note = R.cash_status_note(_row(premium_rate=-0.06))
    assert "避免二级恐慌卖出" in note and "一级赎回" in note
    assert "20日年化 1.42%" in note and "FDR007" in note
    assert "新股申购日历未接入" in note


def test_build_signals_cash_gate_exit_and_hold():
    # 低配且溢价 0.00% + carry 达标 -> P2 补仓
    d1 = pd.DataFrame([_row(current_weight=2.0, target_weight=12.5, deviation=-10.5)])
    s1 = R.build_signals(d1, cash=50000.0, total_assets=100000.0, has_holdings=True, has_targets=True)
    assert s1[0]["priority"] == "P2" and "无溢价损耗" in s1[0]["reason"]
    # 低配但溢价 0.03%（> 买入上限 0.02 且未到卖出窗口 0.05）-> P4 暂停买入
    d2 = pd.DataFrame([_row(current_weight=2.0, target_weight=12.5, deviation=-10.5, premium_rate=0.03)])
    s2 = R.build_signals(d2, cash=50000.0, total_assets=100000.0, has_holdings=True, has_targets=True)
    assert s2[0]["priority"] == "P4" and "类现金框架未满足" in s2[0]["action"]
    # 溢价窗口 -> P5 卖出/切换，优先于 P6
    d3 = pd.DataFrame([_row(premium_rate=0.06)])
    s3 = R.build_signals(d3, cash=10000.0, total_assets=182510.0, has_holdings=True, has_targets=True)
    assert s3[0]["priority"] == "P5" and "溢价窗口" in s3[0]["action"]
    assert s3[0]["suggested_shares"] == pytest.approx(200.0)
    # 正常状态 -> P6 持有，理由带现金框架说明
    d4 = pd.DataFrame([_row()])
    s4 = R.build_signals(d4, cash=10000.0, total_assets=182510.0, has_holdings=True, has_targets=True)
    assert s4[0]["priority"] == "P6" and "现金管理（不估值）" in s4[0]["reason"]
    assert "FDR007" in s4[0]["reason"] and "新股申购日历未接入" in s4[0]["reason"]


def test_datasource_repo_rates_parsing_and_fallback(monkeypatch):
    import etf_monitor.datasource as DS

    store: dict[str, pd.DataFrame] = {}
    monkeypatch.setattr(DS, "read_cache", lambda name: store.get(name))
    monkeypatch.setattr(DS, "write_cache", lambda df, name: store.__setitem__(name, df))
    dates = pd.bdate_range(end="2026-12-28", periods=5)
    monkeypatch.setattr(DS.ak, "repo_rate_hist", lambda start_date, end_date: pd.DataFrame({
        "date": dates, "FR001": [1.25] * 5, "FR007": [1.35] * 5, "FR014": [1.45] * 5,
        "FDR001": [1.23] * 5, "FDR007": [1.30, 1.31, 1.32, 1.33, 1.34], "FDR014": [1.36] * 5,
    }))
    ds = DS.DataSource()
    df = ds.fetch_repo_rates()
    assert df is not None and len(df) == 5
    assert set(df.columns) >= {"date", "FDR007"}
    assert df["FDR007"].iloc[-1] == pytest.approx(1.34)

    # 接口失败 -> 使用本地缓存
    def boom(start_date, end_date):
        raise RuntimeError("network down")
    monkeypatch.setattr(DS.ak, "repo_rate_hist", boom)
    ds2 = DS.DataSource()
    df2 = ds2.fetch_repo_rates()
    assert df2 is not None and len(df2) == 5
    assert any("质押式回购利率接口失败" in w for w in ds2.warnings)


def test_pipeline_injects_cash_fields_and_report(monkeypatch, tmp_db):
    from tests.test_pipeline_integration import DATA_DATE, FakeDS, _holdings, _instruments

    class CashDS(FakeDS):
        def fetch_etf_list(self):
            df = super().fetch_etf_list()
            df = pd.concat([df, pd.DataFrame([
                ("511360", "短融ETF海富通", "债券型", 114.331, 114.3351, DATA_DATE),
            ], columns=df.columns)], ignore_index=True)
            return df

        def fetch_etf_hist(self, code):
            if code == "511360":
                n = 300
                dates = pd.bdate_range(end=DATA_DATE, periods=n)
                close = [114.331 - (n - 1 - i) * 0.0046 for i in range(n)]
                return pd.DataFrame({
                    "date": dates, "open": close,
                    "high": [c + 0.002 for c in close], "low": [c - 0.002 for c in close],
                    "close": close, "volume": [300_000_000.0] * n,
                })
            return super().fetch_etf_hist(code)

        def fetch_etf_nav_hist(self, code):
            if code == "511360":
                n = 300
                dates = pd.bdate_range(end=DATA_DATE, periods=n)
                nav = [114.3351 - (n - 1 - i) * 0.0046 for i in range(n)]
                return pd.DataFrame({"date": dates, "nav": nav,
                                     "growth": [0.0] + [0.00004] * (n - 1)})
            return super().fetch_etf_nav_hist(code)

        def fetch_repo_rates(self):
            dates = pd.bdate_range(end=DATA_DATE, periods=5)
            return pd.DataFrame({"date": dates, "FDR007": [1.32, 1.33, 1.33, 1.34, 1.34]})

    monkeypatch.setattr(PL, "DataSource", lambda: CashDS())
    inst = _instruments()
    inst = pd.concat([inst, pd.DataFrame([{
        "code": "511360", "name": "短融ETF海富通", "type": "unclassified",
        "target_weight": 12.5, "index_code": "", "is_dividend": 0, "is_qdii": 0,
        "is_bond": 1, "is_commodity": 0, "dividend_yield_override": None,
        "grid_up_pct": None, "grid_down_pct": None, "pool_type": "cash",
    }])], ignore_index=True)
    hold = _holdings()
    hold = pd.concat([hold, pd.DataFrame([{"code": "511360", "shares": 200.0, "cost_price": 113.481}])],
                     ignore_index=True)
    res = PL.run_refresh(["159513", "159866", "513920", "510500", "511360"], inst, hold,
                         182510.0, 10643.95, refreshed_on="2026-12-28")
    r = res.diag.set_index("code").loc["511360"]
    assert r["premium_rate"] == pytest.approx((114.331 / 114.3351 - 1) * 100, abs=1e-3)
    assert r["premium_basis"] == "nav_lag"
    assert r["cash_repo_rate"] == pytest.approx(1.34)
    assert r["cash_yield_short_ann"] is not None and r["cash_yield_long_ann"] is not None
    assert r["cash_repo_spread_bp"] is not None
    assert r["cash_worst_day_pct"] is not None
    assert int(r["cash_credit_shock"]) == 0
    notes = str(r["notes"])
    assert "现金管理ETF折溢价" in notes and "FDR007" in notes and "买点待" in notes
    sig = [s for s in res.signals if s["code"] == "511360"][0]
    assert sig["priority"] == "P6" and "现金管理（不估值）" in sig["reason"]
    assert "20日年化" in sig["reason"]

    monkeypatch.setattr(RP.S, "get_config", lambda *a, **k: None)
    monkeypatch.setattr(RP.S, "batch_stats", lambda: {
        "active_count": 0, "pending_count": 0, "running_count": 0,
        "done_count": 0, "executed_amount": 0.0,
    })
    md = RP.build_markdown(res.diag, res.signals, 182510.0, 10643.95)
    assert "### 6.5 类现金 ETF 检查表" in md
    assert "买①≤+0.02%且carry不劣" in md and "基准FDR007" in md and "信用冲击" in md
