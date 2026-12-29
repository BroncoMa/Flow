"""汇率接入与实时 IOPV 估算单测（metrics / datasource / pipeline / storage / report）。"""

from __future__ import annotations

import pandas as pd
import pytest

from etf_monitor import config as C
from etf_monitor import datasource as DS
from etf_monitor import metrics as M
from etf_monitor import report as RP
from etf_monitor import rules_config as RC
from etf_monitor import storage as S
from etf_monitor.pipeline import run_refresh
from tests.test_pipeline_integration import FakeDS, _holdings, _instruments, _ohlc


# ---------------------------------------------------------------------------
# 1) 纯函数：估算 IOPV / 溢价 / 历史同口径序列
# ---------------------------------------------------------------------------
def test_calc_premium_iopv_edges():
    assert M.calc_premium_iopv(1.50, 1.40) == pytest.approx(7.142857, abs=1e-4)
    assert M.calc_premium_iopv(None, 1.40) is None
    assert M.calc_premium_iopv(1.50, 0.0) is None
    assert M.calc_premium_iopv(1.50, None) is None
    assert M.calc_premium_iopv(float("nan"), 1.40) is None


def test_estimate_iopv_live_single_and_multi_day():
    dates = pd.to_datetime(["2026-12-23", "2026-12-24", "2026-12-25"])
    idx = pd.Series([100.0, 101.5, 103.0225], index=dates)
    fx = pd.Series([5.0, 5.05, 5.05], index=dates)
    # 单日：指数 +1.5%、日元 +1%
    r = M.estimate_iopv_live(1.40, dates[0], idx, fx, dates[1])
    assert r["quality"] == "ok"
    assert r["days"] == 1
    assert r["iopv_date"] == "2026-12-24"
    assert r["iopv"] == pytest.approx(1.40 * 1.015 * 1.01, abs=1e-5)
    assert r["index_ret_pct"] == pytest.approx(1.5, abs=1e-4)
    assert r["fx_ret_pct"] == pytest.approx(1.0, abs=1e-4)
    # 两日复利
    r2 = M.estimate_iopv_live(1.40, dates[0], idx, fx, dates[2])
    assert r2["days"] == 2
    assert r2["iopv"] == pytest.approx(1.40 * 1.030225 * 1.01, abs=1e-5)
    # 同日（无增量）
    r3 = M.estimate_iopv_live(1.40, dates[1], idx, fx, dates[1])
    assert r3["quality"] == "same_day"
    assert r3["days"] == 0
    assert r3["iopv"] == pytest.approx(1.40)
    assert r3["iopv_date"] == "2026-12-24"


def test_estimate_iopv_live_missing_and_invalid():
    dates = pd.to_datetime(["2026-12-23", "2026-12-24"])
    idx = pd.Series([100.0, 130.0], index=dates)  # +30% 超出 5% 异常阈值
    fx = pd.Series([5.0, 5.0], index=dates)
    assert M.estimate_iopv_live(None, dates[0], idx, fx, dates[1])["quality"] == "missing"
    assert M.estimate_iopv_live(1.40, dates[1], idx, fx, dates[1])["quality"] == "same_day"
    bad = M.estimate_iopv_live(1.40, dates[0], idx, fx, dates[1])
    assert bad["quality"] == "invalid" and bad["iopv"] is None
    # 缺汇率时不能推断
    assert M.estimate_iopv_live(1.40, dates[0], idx, None, dates[1])["iopv"] is None


def test_iopv_series_reproduces_exact_premium():
    """当价格 = IOPV × (1 + 设定溢价) 时，iopv_series 应精确还原设定溢价，无 1 日 lag 偏差。"""
    dates = pd.bdate_range("2026-09-01", periods=40)
    idx = pd.Series([100.0 * (1.0 + 0.003 * i) for i in range(40)], index=dates)
    fx = pd.Series([5.0] * 40, index=dates)
    nav = idx * 0.01466  # lag0：nav[t] 与 idx[t] 同步
    nav.iloc[-1] = float("nan")  # 模拟 QDII 当日净值未披露
    true_prem = 2.0
    close = (idx * 0.01466) * (1.0 + true_prem / 100.0)
    iopv, prem = M.iopv_series(close, nav, idx, fx)
    assert iopv is not None and prem is not None
    assert prem.iloc[-1] == pytest.approx(true_prem, abs=0.01)
    # 旧滞后口径未补当日指数涨幅，会系统性高估约 0.3pp
    old_prem = M.premium_series(close, nav)
    assert old_prem.iloc[-1] > prem.iloc[-1] + 0.2
    assert M.percentile_value(prem, 20, 250) == pytest.approx(true_prem, abs=0.01)
    assert M.percentile_rank(prem, 250) == pytest.approx(100.0, abs=0.01)


def test_iopv_series_handles_missing_data():
    dates = pd.bdate_range("2026-09-01", periods=30)
    idx = pd.Series(range(100, 130), index=dates, dtype=float)
    nav = pd.Series([1.4] * 30, index=dates)
    close = pd.Series([1.5] * 30, index=dates)
    assert M.iopv_series(None, nav, idx, None) == (None, None)
    assert M.iopv_series(close, None, idx, None) == (None, None)
    assert M.iopv_series(close, nav, None, None) == (None, None)
    # 部分指数缺失日不推断、直接剔除
    idx_partial = idx.copy()
    idx_partial.iloc[10] = float("nan")
    _, prem = M.iopv_series(close, nav, idx_partial, None)
    assert prem is not None and len(prem) < 30


# ---------------------------------------------------------------------------
# 2) 数据源降级：接口失败时读缓存并告警，不编造数值
# ---------------------------------------------------------------------------
def test_datasource_fx_and_overseas_fallback_cache(tmp_db, monkeypatch):
    fx_cache = pd.DataFrame({
        "date": pd.to_datetime(["2026-12-24", "2026-12-25"]),
        "美元": [670.4, 670.0], "日元": [4.1447, 4.1342], "港元": [85.545, 85.483],
    })
    idx_cache = pd.DataFrame({"date": pd.to_datetime(["2026-12-24"]), "close": [60000.0]})
    nav_cache = pd.DataFrame({
        "code": ["159866"], "nav": [1.4662], "nav_date": [pd.Timestamp("2026-12-25")],
        "subscribe_status": ["开放"], "redeem_status": ["开放"],
    })
    S.write_cache(fx_cache, "fx_boc_safe")
    S.write_cache(idx_cache, "overseas_index_global_sina_日经225指数")
    S.write_cache(nav_cache, "fund_spot_nav_ths")
    # 让缓存过期，强制走接口失败 -> 降级缓存分支
    import os
    import time
    old = time.time() - 24 * 3600
    for name in ("fx_boc_safe", "overseas_index_global_sina_日经225指数", "fund_spot_nav_ths"):
        os.utime(C.CACHE_DIR / f"{name}.parquet", (old, old))

    class _BrokenAK:
        def currency_boc_safe(self):
            raise RuntimeError("network down")

        def fund_etf_spot_ths(self):
            raise RuntimeError("network down")

        def index_global_hist_sina(self, symbol):
            raise RuntimeError("network down")

    monkeypatch.setattr(DS, "ak", _BrokenAK())
    ds = DS.DataSource()
    assert ds.fetch_fx_rates().equals(fx_cache.assign(date=pd.to_datetime(fx_cache["date"])))
    assert ds.fetch_fund_spot_nav().iloc[0]["subscribe_status"] == "开放"
    assert ds.fetch_overseas_index_daily("日经225指数", "global_sina").iloc[0]["close"] == 60000.0
    assert len(ds.warnings) == 3


def test_fetch_fund_spot_nav_fills_latest_nav(tmp_db, monkeypatch):
    """159513 当日净值未披露时，当前-单位净值为 NaN，需用「最新-单位净值」兜底。"""
    raw = pd.DataFrame({
        "基金代码": ["159513"], "当前-单位净值": [None], "前一日-单位净值": [1.5566],
        "增长率": [None], "最新-交易日": ["2026-12-24"], "查询日期": ["2026-12-25"],
        "申购状态": ["开放"], "赎回状态": ["开放"], "最新-单位净值": [1.5566],
    })

    class _AK:
        def fund_etf_spot_ths(self):
            return raw

    monkeypatch.setattr(DS, "ak", _AK())
    df = DS.DataSource().fetch_fund_spot_nav()
    assert df.iloc[0]["nav"] == pytest.approx(1.5566)
    assert df.iloc[0]["nav_date"] == pd.Timestamp("2026-12-24")


# ---------------------------------------------------------------------------
# 3) Pipeline 集成：决策溢价 / 参考 IOPV / 存储与报告
# ---------------------------------------------------------------------------
class _FXFakeDS(FakeDS):
    """带汇率、同花顺最新净值、海外指数与同花顺申赎状态的离线数据源。"""

    def __init__(self, iopv_after_data_date: bool = False, iopv_before_data_date: bool = False):
        super().__init__()
        self.iopv_after_data_date = iopv_after_data_date
        self.iopv_before_data_date = iopv_before_data_date

    def _dates(self):
        return _ohlc()["date"]

    def fetch_fx_rates(self):
        d = self._dates()
        fx = pd.DataFrame({"date": d, "美元": [700.0] * len(d), "日元": [5.0] * len(d),
                           "港元": [90.0] * len(d)})
        fx.loc[fx.index[-1], "日元"] = 5.05  # +1%
        return fx

    def fetch_fund_spot_nav(self):
        d = self._dates()
        # 基准净值定在倒数第二日（T-1），给 IOPV 留一天增量
        return pd.DataFrame({
            "code": ["159866"], "nav": [1.40], "nav_date": [d.iloc[-2]],
            "subscribe_status": ["开放"], "redeem_status": ["暂停"],
        })

    def fetch_overseas_index_daily(self, symbol, source):
        d = self._dates()
        if self.iopv_after_data_date:
            d = pd.DatetimeIndex(list(d) + [d.iloc[-1] + pd.Timedelta(days=1)])
        elif self.iopv_before_data_date:
            d = d[:-1]
        close = [100.0] * len(d)
        close[-1] = 102.0  # 最后一日 +2%
        return pd.DataFrame({"date": d, "close": close})


def _refresh_with(monkeypatch, tmp_db, ds):
    monkeypatch.setattr("etf_monitor.pipeline.DataSource", lambda: ds)
    return run_refresh(
        _instruments()["code"].tolist(), _instruments(), _holdings(),
        182510.95, 5887.95, refreshed_on="2026-12-19",
    )


def test_pipeline_iopv_drives_decision_premium(monkeypatch, tmp_db):
    res = _refresh_with(monkeypatch, tmp_db, _FXFakeDS())
    r = res.diag.set_index("code").loc["159866"]
    px = float(r["price"])
    expected_iopv = 1.40 * 1.02 * 1.01
    assert r["premium_basis"] == "iopv_est"
    assert r["iopv_est"] == pytest.approx(expected_iopv, abs=1e-4)
    assert r["premium_rate"] == pytest.approx((px / expected_iopv - 1.0) * 100.0, abs=0.01)
    assert r["premium_lag"] == pytest.approx((px / 1.40 - 1.0) * 100.0, abs=0.01)
    assert r["premium_rate"] < r["premium_lag"] - 2.0
    assert r["index_ret_pct"] == pytest.approx(2.0, abs=0.01)
    assert r["fx_ret_pct"] == pytest.approx(1.0, abs=0.01)
    assert r["fx_code"] == "日元" and r["fx_rate"] == pytest.approx(0.0505, abs=1e-5)
    assert r["subscribe_status"] == "开放" and r["redeem_status"] == "暂停"
    assert all(k in C.DIAG_COLUMNS for k in ("fx_code", "fx_rate", "iopv_est", "iopv_date",
                                             "premium_basis", "premium_lag", "subscribe_status"))
    # 存储 roundtrip
    loaded = S.load_snapshot("2026-12-19").set_index("code").loc["159866"]
    assert loaded["iopv_est"] == pytest.approx(r["iopv_est"], abs=1e-4)
    assert loaded["premium_basis"] == "iopv_est"
    assert loaded["fx_code"] == "日元"
    # 报告 §3.5 呈现
    md = RP.build_markdown(res.diag, res.signals, 182510.95, 5887.95, res.warnings)
    assert "### 6.2 跨境 ETF 汇率与实时 IOPV 估算" in md
    assert "IOPV实时估算" in md and "申开放/赎暂停" in md
    assert "汇率(CNY/单位)" in md


def test_pipeline_reference_iopv_not_used_for_decision(monkeypatch, tmp_db):
    """IOPV 日晚于行情日时只给参考值，决策溢价仍用滞后净值，防止错配。"""
    res = _refresh_with(monkeypatch, tmp_db, _FXFakeDS(iopv_after_data_date=True))
    r = res.diag.set_index("code").loc["159866"]
    assert r["premium_basis"] == "nav_lag"
    assert r["premium_iopv"] is None
    assert r["iopv_est"] is not None and r["iopv_date"] > r["data_date"]
    assert r["premium_rate"] == pytest.approx(r["premium_lag"], abs=0.001)
    assert "晚于行情日" in r["notes"]
    md = RP.build_markdown(res.diag, res.signals, 182510.95, 5887.95, res.warnings)
    assert "参考IOPV（晚于行情日）" in md


def test_pipeline_stale_iopv_note(monkeypatch, tmp_db):
    """指数在行情日无更新时如实提示，决策溢价用滞后净值。"""
    res = _refresh_with(monkeypatch, tmp_db, _FXFakeDS(iopv_before_data_date=True))
    r = res.diag.set_index("code").loc["159866"]
    assert r["premium_basis"] == "nav_lag"
    assert "无更新" in r["notes"]
    md = RP.build_markdown(res.diag, res.signals, 182510.95, 5887.95, res.warnings)
    assert "IOPV滞后（指数未更新）" in md


def test_anchor_judge_labels_iopv_basis():
    from etf_monitor import anchors as A
    anc = A.evaluate("159513", {
        "premium_rate": 16.21, "premium_basis": "iopv_est",
        "premium_q20_1y": 3.30, "premium_rank_1y": 97.6,
    })
    assert "实时估算IOPV" in anc["anchor_judge"]
    anc2 = A.evaluate("159513", {"premium_rate": 16.21, "premium_basis": "nav_lag"})
    assert "滞后净值口径" in anc2["anchor_judge"]


def test_fx_iopv_config_mapping():
    cfg = RC.FX_IOPV
    assert set(cfg["cross_border"]) >= {"159513", "159866", "159920", "513920"}
    assert cfg["cross_border"]["159866"]["fx"] == "日元"
    assert cfg["cross_border"]["159513"]["index"] == ".NDX"
    assert cfg["fx_unit"] == 100.0
