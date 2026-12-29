"""市场状态（三势战法 + 多指数加权）测试：指标口径、判定优先级、下跌确认。"""

from __future__ import annotations

import pandas as pd

from etf_monitor import market_state as MS


def _make_hist(ret30: float, amp30: float | None, ret60: float) -> pd.DataFrame:
    """构造 80 根日线，使 30日涨幅=ret30、60日跌幅=ret60（单位 %）。

    amp30 不为 None 时设定近 30 日高低点使振幅=amp30%（要求收盘落在带内）；
    amp30=None 时高低点取 close±0.1（自然最小振幅）。
    """
    n = 80
    dates = pd.date_range("2026-08-01", periods=n, freq="B")
    base30 = 100.0
    last = base30 * (1.0 + ret30 / 100.0)
    base60 = last / (1.0 + ret60 / 100.0)
    close = [base60] * (n - 61) + [base60]
    # -60..-32：从 base60 线性到 base30
    for k in range(1, 30):
        close.append(base60 + (base30 - base60) * k / 30.0)
    close.append(base30)  # index -31
    for k in range(1, 31):
        close.append(base30 + (last - base30) * k / 30.0)  # index -30..-1
    close[-1] = last
    high = [c + 0.1 for c in close]
    low = [c - 0.1 for c in close]
    if amp30 is not None:
        band = base30 * amp30 / 200.0
        for i in range(n - 30, n):
            high[i] = max(close[i], base30 + band)
            low[i] = min(close[i], base30 - band)
    return pd.DataFrame({"date": dates, "open": close, "high": high, "low": low, "close": close})


def test_market_state_range():
    """30日涨幅 -1.00%、振幅 6.68%、60日跌幅 -7.35% → 震荡趋势 → 量化定投+网格。"""
    hist = _make_hist(-1.00, 6.68, -7.35)
    r = MS.evaluate(hist)
    assert r["ok"] is True
    assert abs(r["ret30"] - (-1.00)) < 0.05
    assert abs(r["amp30"] - 6.68) < 0.05
    assert abs(r["ret60"] - (-7.35)) < 0.05
    assert r["label"] == "震荡趋势"
    assert r["state"] == "range"
    assert "量化定投" in r["advice"] and "网格" in r["advice"]


def test_market_state_priority_down_over_up():
    """单指数模式下 60日跌幅 <= -8% 且 30日涨幅 >= 10% → 下跌趋势优先（down > up > range）。"""
    hist = _make_hist(12.0, None, -10.0)
    r = MS.evaluate(hist)
    assert r["label"] == "下跌趋势"
    assert "防御" in r["advice"]


def test_market_state_priority_up_over_range():
    """30日涨幅 >= 10% 且 30日振幅 <= 15% → 上涨趋势（up > range）。"""
    hist = _make_hist(12.0, None, 0.0)
    r = MS.evaluate(hist)
    assert r["amp30"] <= 15.0
    assert r["ret30"] >= 10.0
    assert r["label"] == "上涨趋势"
    assert "仅作提示" in r["advice"]


def test_market_state_multi_index_avoids_false_defense():
    """上证 60 日大跌但成长/沪深300 走强 → 加权后不判防御（单指数会误判）。"""
    main = _make_hist(0.0, None, -30.0)     # 上证权重 0.45
    hs300 = _make_hist(0.0, None, 20.0)     # 沪深300 权重 0.30
    cyb = _make_hist(0.0, None, 30.0)       # 创业板指 权重 0.25
    r = MS.evaluate(main, extras={"sh000300": hs300, "sz399006": cyb})
    # 加权 60 日 = 0.45×(-30) + 0.30×20 + 0.25×30 = -13.5 + 6 + 7.5 = 0
    assert abs(r["ret60"] - 0.0) < 0.2
    assert r["state"] != "down"
    assert len(r["components"]) == 3
    # 单指数（只看上证）会直接判防御
    single = MS.evaluate(main)
    assert single["state"] == "down"


def test_market_state_down_needs_confirmation_when_weights_split():
    """加权跌幅达标但下跌指数权重未过半 → 首个刷新日不切换防御，连续第二日才确认。"""
    main = _make_hist(0.0, None, -40.0)     # 权重 0.45，跌幅 -40%
    hs300 = _make_hist(0.0, None, 10.0)     # 权重 0.30
    cyb = _make_hist(0.0, None, 10.0)       # 权重 0.25
    extras = {"sh000300": hs300, "sz399006": cyb}
    r1 = MS.evaluate(main, extras=extras)
    assert r1["ret60"] <= -8.0
    assert r1["down_weight_share"] < 0.5
    assert r1["state"] == "neutral"
    assert "下跌确认不足" in r1["note"]
    r2 = MS.evaluate(main, extras=extras, prev=r1)
    assert r2["down_days"] == 2
    assert r2["state"] == "down"
    # 未命中时计数归零
    r3 = MS.evaluate(_make_hist(0.0, None, 5.0), extras=extras, prev=r2)
    assert r3["down_days"] == 0


def test_market_state_missing_extra_index_is_explicit():
    """缺失指数不推断：只按可得指数加权，并在 note 中列明。"""
    main = _make_hist(-1.0, 6.0, -7.0)
    r = MS.evaluate(main, extras={"sh000300": None, "sz399006": None})
    assert r["ok"] is True
    assert set(r["missing"]) == {"沪深300", "创业板指"}
    assert "缺失指数未参与加权" in r["note"]


def test_market_state_insufficient_data():
    """数据不足 61 个交易日 → ok=False，不强行推断。"""
    hist = _make_hist(-1.0, 6.0, -7.0).head(30)
    assert len(hist) == 30
    r = MS.evaluate(hist)
    assert r["ok"] is False
    assert r["label"] == "数据缺失"
