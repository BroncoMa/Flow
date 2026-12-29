"""pipeline 集成测试：用假数据源跑 run_refresh，覆盖 Phase 1/2 的关键缺陷场景。

不联网、不触碰生产库（tmp_db 隔离），数据源为固定 DataFrame。
"""

from __future__ import annotations

import pandas as pd
import pytest

from etf_monitor import pipeline as PL
from etf_monitor import portfolio as P
from etf_monitor import storage as S

TOTAL = 100000.0
CASH = 50000.0
DATA_DATE = "2026-12-18"


def _ohlc(n: int = 120, base: float = 1.0) -> pd.DataFrame:
    dates = pd.bdate_range(end=DATA_DATE, periods=n)
    close = [base * (1.0 + 0.0008) ** i for i in range(n)]
    return pd.DataFrame({
        "date": dates, "open": close,
        "high": [c * 1.01 for c in close], "low": [c * 0.99 for c in close],
        "close": close, "volume": [1_000_000.0] * n,
    })


def _index_hist(n: int = 800) -> pd.DataFrame:
    """约 3 年指数日线：PE 从 40 单调降到 24（最新分位≈0 → 低估）。"""
    dates = pd.bdate_range(end=DATA_DATE, periods=n)
    close = [100.0 + 0.01 * i for i in range(n)]
    pe = [40.0 - 0.02 * i for i in range(n)]
    return pd.DataFrame({
        "date": dates, "open": close,
        "high": [c * 1.005 for c in close], "low": [c * 0.995 for c in close],
        "close": close, "pe_ttm": pe,
    })


class FakeDS:
    """固定数据源：行情/指数/债券/黄金都返回本地构造的 DataFrame。"""

    def __init__(self):
        self.warnings: list[str] = []

    def fetch_etf_list(self):
        return pd.DataFrame([
            ("159513", "纳斯达克100ETF", "海外股票型", 1.50, 1.40, DATA_DATE),
            ("159866", "日经ETF工银", "海外股票型", 1.50, None, None),
            ("513920", "港股通央企红利ETF", "股票型", 1.55, None, None),
            ("510500", "中证500ETF南方", "股票型", 6.50, 6.40, DATA_DATE),
        ], columns=["code", "name", "fund_type", "price", "nav", "nav_date"])

    def fetch_etf_hist(self, code):
        return _ohlc()

    def fetch_fund_info_ths(self, code):
        return {"code": code, "share_yi": 50.0, "share_date": "2026-09-30",
                "mgmt_fee": "0.50%", "cust_fee": "0.10%"}

    def fetch_etf_nav_hist(self, code):
        h = _ohlc()
        if code == "159866":
            # 净值缺失（QDII 未披露）：不能推断溢价率
            return pd.DataFrame({"date": h["date"], "nav": [None] * len(h),
                                 "growth": [None] * len(h)})
        return pd.DataFrame({"date": h["date"], "nav": h["close"],
                             "growth": h["close"].pct_change().fillna(0.0)})

    def fetch_index_hist(self, index_code):
        return _index_hist()

    def fetch_index_value(self, index_code):
        return {"index_code": index_code, "index_name": "测试指数", "date": DATA_DATE,
                "pe1": 24.0, "pe2": 25.0, "div1": 1.5, "div2": 1.6}

    def fetch_legu(self, symbol, kind):
        return pd.DataFrame({"date": _index_hist(300)["date"], "value": [2.0] * 300})

    def fetch_bond_history(self):
        h = _index_hist()
        return pd.DataFrame({"date": h["date"], "cn10y": [2.1] * len(h),
                             "cn30y": [2.4] * len(h), "us10y": [4.0] * len(h)})

    def fetch_gold(self):
        return {"price": 3663.0, "date": DATA_DATE, "pct_3y": 55.0}

    def fetch_index_daily(self, symbol, cache_name=None):
        return _index_hist()

    def fetch_sse_index_hist(self):
        return _index_hist()

    def fetch_fx_rates(self):
        return None

    def fetch_fund_spot_nav(self):
        return None

    def fetch_overseas_index_daily(self, symbol, source):
        return None

    def fetch_sse_etf_shares(self, code, lookback_days=25):
        return None

    def fetch_repo_rates(self):
        return None


def _instruments() -> pd.DataFrame:
    rows = [
        ("159513", "纳斯达克100ETF", "", 0),
        ("159866", "日经ETF工银", "000905", 1),
        ("513920", "港股通央企红利ETF", "", 0),
        ("510500", "中证500ETF南方", "000905", 0),
    ]
    out = []
    for code, name, idx, qdii in rows:
        out.append({
            "code": code, "name": name, "type": "unclassified",
            "target_weight": 8.0, "index_code": idx,
            "is_dividend": 1 if code == "513920" else 0,
            "is_qdii": qdii, "is_bond": 0, "is_commodity": 0,
            "dividend_yield_override": None, "grid_up_pct": None, "grid_down_pct": None,
            "pool_type": "core",
        })
    out[0]["target_weight"] = 10.0   # 159513
    out[1]["target_weight"] = 10.0   # 159866 低配 -> 触发补仓判断
    return pd.DataFrame(out)


def _holdings() -> pd.DataFrame:
    return pd.DataFrame([
        {"code": "159513", "shares": 1000.0, "cost_price": 1.40},
        {"code": "159866", "shares": 0.0, "cost_price": None},
        {"code": "513920", "shares": 10000.0, "cost_price": 1.49},
        {"code": "510500", "shares": 1000.0, "cost_price": 6.90},
    ])


@pytest.fixture()
def fake_ds(monkeypatch):
    monkeypatch.setattr(PL, "DataSource", lambda: FakeDS())
    return FakeDS


def _refresh(fake_ds, refreshed_on: str):
    return PL.run_refresh(
        ["159513", "159866", "513920", "510500"],
        _instruments(), _holdings(), TOTAL, CASH, refreshed_on=refreshed_on,
    )


def test_flags_explicit_zero_end_to_end(fake_ds, tmp_db):
    """meta.is_qdii=0 时实际 flags 为 0（自动推断会因「海外股票型」判成 1）。"""
    res = _refresh(fake_ds, "2026-12-19")
    d = res.diag.set_index("code")
    assert int(d.loc["159513", "is_qdii"]) == 0
    assert int(d.loc["159866", "is_qdii"]) == 1          # 未填则回退自动推断
    # 跨境标的的 IOPV/滞后溢价按 FX_IOPV.cross_border 计算，与 QDII 专属闸门解耦
    assert d.loc["159513", "premium_grade"] is None      # 非 QDII 不套 QDII 溢价分档


def test_qdii_premium_missing_no_buy_signal(fake_ds, tmp_db):
    """159866 低估+低配但净值缺失 -> 溢价率 None -> 不出 P2，给出「溢价率数据缺失」提示。"""
    res = _refresh(fake_ds, "2026-12-19")
    d = res.diag.set_index("code")
    assert pd.isna(d.loc["159866", "premium_rate"])
    sigs = {s["code"]: s for s in res.signals}
    assert sigs["159866"]["priority"] != "P2"
    assert sigs["159866"]["suggested_amount"] is None
    assert "溢价率数据缺失" in sigs["159866"]["reason"]


def test_missing_and_degraded_counts(fake_ds, tmp_db):
    """513920 无股息率数据 -> status 数据缺失 + 主锚降级，组合缺失统计要能统计到。"""
    res = _refresh(fake_ds, "2026-12-19")
    ps = P.summarize(res.diag, TOTAL, CASH)
    assert ps["missing_count"] >= 1
    assert "513920" in ps["missing_codes"]
    assert "513920" in ps["degraded_codes"]
    assert res.diag["status_tag"].tolist()


def test_two_refresh_days_two_snapshots(fake_ds, tmp_db):
    """同一份行情缓存、不同刷新日 -> 生成 2 条不同 snapshot_date 的快照。"""
    r1 = _refresh(fake_ds, "2026-12-19")
    r2 = _refresh(fake_ds, "2026-12-20")
    assert r1.snapshot_date == "2026-12-19" and r2.snapshot_date == "2026-12-20"
    assert r1.data_date == DATA_DATE and r2.data_date == DATA_DATE
    dates = S.list_snapshot_dates()
    assert dates[:2] == ["2026-12-20", "2026-12-19"]
    snap = S.load_snapshot("2026-12-20")
    assert set(snap["data_date"]) == {DATA_DATE}          # 行情日与快照日解耦
    assert S.get_config("snapshot_date") == "2026-12-20"
    assert S.get_config("market_data_date") == DATA_DATE


def test_snapshot_columns_and_rules_stability(fake_ds, tmp_db):
    """诊断表包含新增列 stop_soft / pool_type，且每只标的最多一条信号。"""
    res = _refresh(fake_ds, "2026-12-19")
    for col in ("stop_soft", "pool_type", "ret_20d", "above_ma20", "avg_amount_20d"):
        assert col in res.diag.columns
    codes = [s["code"] for s in res.signals]
    assert len(codes) == len(set(codes))
    assert all(s["priority"] in ("P0", "P1", "P2", "P3", "P4", "P5", "P6") for s in res.signals)
