"""市场状态（三势战法）测试：30日涨幅/30日振幅/60日跌幅与判定优先级。"""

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
    """60日跌幅 <= -8% 且 30日涨幅 >= 10% → 下跌趋势优先（down > up > range）。"""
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


def test_market_state_insufficient_data():
    """数据不足 61 个交易日 → ok=False，不强行推断。"""
    hist = _make_hist(-1.0, 6.0, -7.0).head(30)
    assert len(hist) == 30
    r = MS.evaluate(hist)
    assert r["ok"] is False
    assert r["label"] == "数据缺失"
