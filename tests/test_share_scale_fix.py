"""份额规模口径根治：交易所日频份额统一规模，同花顺仅作费率来源/兜底。"""
import pandas as pd
import pytest

from etf_monitor import datasource as DS
from etf_monitor import pipeline as PL
from etf_monitor.storage import write_cache
from tests.test_pipeline_integration import DATA_DATE, FakeDS, _holdings, _instruments


def _share_df(shares: list[float]) -> pd.DataFrame:
    dates = list(pd.bdate_range(end=DATA_DATE, periods=len(shares)))
    return pd.DataFrame({"date": dates, "shares": shares})


def test_fetch_fund_info_ths_failure_warns_fee_only(monkeypatch, tmp_db):
    """同花顺失效时重试 3 次，降级缓存只报「费率信息」，不再误报「份额规模」。"""
    code = "518680"
    write_cache(pd.DataFrame([{
        "code": code, "share_yi": 9.03, "share_date": "2026-09-30",
        "mgmt_fee": "0.15%", "cust_fee": "0.05%",
        "fetched_at": "2026-12-28 17:00:00",
    }]), f"fund_info_ths_{code}")
    calls: list[str] = []

    def boom(symbol):
        calls.append(symbol)
        raise ValueError("未找到基金信息，可能网页结构已变化")

    monkeypatch.setattr("etf_monitor.datasource.ak.fund_info_ths", boom)
    monkeypatch.setattr("etf_monitor.datasource.time.sleep", lambda _: None)
    ds = DS.DataSource()
    info = ds.fetch_fund_info_ths(code)
    assert info["mgmt_fee"] == "0.15%"
    assert calls == [code] * 3
    assert any("费率信息接口失败，使用本地缓存" in w for w in ds.warnings)
    assert not any("基金份额规模接口失败" in w for w in ds.warnings)


def test_pipeline_uses_daily_shares_for_non_framework_codes(monkeypatch, tmp_db):
    """非买卖点框架标的（518680 上交所、159866 深交所）也用日频份额算规模。"""
    class ScaleDS(FakeDS):
        def __init__(self):
            super().__init__()
            self.share_calls: list[str] = []

        def fetch_etf_list(self):
            base = super().fetch_etf_list()
            base.loc[base["code"] == "159866", "nav"] = 1.48
            base.loc[base["code"] == "159866", "nav_date"] = DATA_DATE
            extra = pd.DataFrame([("518680", "金ETF富国", "商品型", 8.0, 7.9, DATA_DATE)],
                                 columns=base.columns)
            return pd.concat([base, extra], ignore_index=True)

        def fetch_fund_info_ths(self, code):
            # 季度份额故意与日频差异巨大，验证规模不取季度缓存
            return {"code": code, "share_yi": 50.0, "share_date": "2026-09-30",
                    "mgmt_fee": "0.15%", "cust_fee": "0.05%"}

        def fetch_sse_etf_shares(self, code, lookback_days=25):
            self.share_calls.append(code)
            return _share_df([8.40e8] * 20 + [8.4937e8]) if code == "518680" else None

        def fetch_szse_etf_shares(self, code, lookback_days=25):
            self.share_calls.append(code)
            return _share_df([12.74e8] * 20 + [12.75e8]) if code == "159866" else None

    ds = ScaleDS()
    monkeypatch.setattr(PL, "DataSource", lambda: ds)
    inst = pd.concat([_instruments(), pd.DataFrame([{
        "code": "518680", "name": "金ETF富国", "type": "unclassified",
        "target_weight": 8.0, "index_code": "", "is_dividend": 0, "is_qdii": 0,
        "is_bond": 0, "is_commodity": 1, "dividend_yield_override": None,
        "grid_up_pct": None, "grid_down_pct": None, "pool_type": "core",
    }])], ignore_index=True)
    res = PL.run_refresh(["518680", "159866"], inst, _holdings(), 200000.0, 50000.0,
                         refreshed_on="2026-12-28")
    assert set(ds.share_calls) == {"518680", "159866"}
    d = res.diag.set_index("code")
    for code, shares in (("518680", 8.4937e8), ("159866", 12.75e8)):
        nav = float(d.loc[code, "nav"])
        assert float(d.loc[code, "fund_scale"]) == pytest.approx(shares * nav / 1e8, abs=0.02)
        assert float(d.loc[code, "fund_scale"]) != pytest.approx(50.0 * nav, abs=0.02)


def test_pipeline_falls_back_to_ths_share_when_daily_missing(monkeypatch, tmp_db):
    """日频份额缺失时仍回退同花顺季度份额，规模不丢。"""
    class NoSharesDS(FakeDS):
        def fetch_etf_list(self):
            base = super().fetch_etf_list()
            base.loc[base["code"] == "159866", "nav"] = 1.48
            base.loc[base["code"] == "159866", "nav_date"] = DATA_DATE
            return base

    monkeypatch.setattr(PL, "DataSource", lambda: NoSharesDS())
    res = PL.run_refresh(["159866"], _instruments(), _holdings(), 200000.0, 50000.0,
                         refreshed_on="2026-12-28")
    r = res.diag.set_index("code").loc["159866"]
    assert float(r["fund_scale"]) == pytest.approx(50.0 * float(r["nav"]), abs=0.02)
