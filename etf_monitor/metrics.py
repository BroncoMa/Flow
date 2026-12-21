"""指标计算：历史分位、ERP、最大回撤、相关性、溢价率。"""

from __future__ import annotations

import math

import pandas as pd

from . import config as C


def percentile_of_latest(series: pd.Series, prefer_years: int = C.PCT_PREFER_YEARS,
                         min_years: int = C.PCT_MIN_YEARS) -> tuple[float | None, str | None]:
    """计算序列最新值在近 prefer_years 年中的分位（%）。

    数据不足 prefer_years 年时降级为近 min_years 年并标注；
    仍不足则返回 (None, None)（页面显示“数据缺失”）。
    series: 以日期为索引、按时间升序的数值序列。
    """
    if series is None:
        return None, None
    s = series.dropna()
    if s.empty:
        return None, None
    s = s.sort_index()
    latest = float(s.iloc[-1])
    last_date = s.index.max()
    for years, label in ((prefer_years, f"近{prefer_years}年"), (min_years, f"近{min_years}年")):
        cutoff = last_date - pd.DateOffset(years=years)
        sub = s[s.index >= cutoff]
        if len(sub) < 10:
            continue
        span = (sub.index.max() - sub.index.min()).days / 365.25
        if span >= years - 0.25:
            pct = (sub <= latest).mean() * 100.0
            return round(float(pct), 1), label
    # 仍不足 3 年：若至少覆盖 1.5 年，用全部可用历史计算并显式标注；否则视为数据缺失
    sub = s
    span = (sub.index.max() - sub.index.min()).days / 365.25
    if len(sub) >= 10 and span >= 1.5:
        pct = (sub <= latest).mean() * 100.0
        return round(float(pct), 1), f"可用历史{span:.1f}年（不足3年）"
    return None, None


def window_percentile(series: pd.Series | None, years: float) -> float | None:
    """最新值在近 years 年窗口内的分位（%）；窗口内数据不足 years-0.25 年则返回 None。"""
    if series is None:
        return None
    s = series.dropna().sort_index()
    if s.empty:
        return None
    last_date = s.index.max()
    sub = s[s.index >= last_date - pd.Timedelta(days=int(years * 365.25))]
    if len(sub) < 10:
        return None
    span = (sub.index.max() - sub.index.min()).days / 365.25
    if span < years - 0.25:
        return None
    return round(float((sub <= float(s.iloc[-1])).mean() * 100.0), 1)


def max_drawdown(close: pd.Series, window: int = 250) -> float | None:
    """近 window 个交易日最大回撤（%）。"""
    if close is None:
        return None
    c = close.dropna()
    if len(c) < 20:
        return None
    c = c.iloc[-window:]
    dd = c / c.cummax() - 1.0
    return round(float(dd.min() * 100.0), 2)


def correlation(a_close: pd.Series, b_close: pd.Series, window: int) -> float | None:
    """两只标的日收益率在近 window 个共同交易日上的相关系数。"""
    if a_close is None or b_close is None:
        return None
    df = pd.concat([a_close.rename("a"), b_close.rename("b")], axis=1).dropna()
    if len(df) < 20:
        return None
    r = df.pct_change().dropna()
    if len(r) < max(20, int(window * 0.7)):
        return None
    r = r.iloc[-window:]
    if r["a"].std() == 0 or r["b"].std() == 0:
        return None
    return round(float(r["a"].corr(r["b"])), 3)


def calc_erp(pe_series: pd.Series | None, bond_hist: pd.DataFrame | None) -> tuple[float | None, float | None, str | None]:
    """股债性价比 ERP = 1/PE − 10 年期国债收益率。

    返回 (最新ERP%, ERP历史分位%, 窗口标签)。需要 PE 历史序列与国债收益率历史对齐。
    """
    if pe_series is None or bond_hist is None:
        return None, None, None
    pe = pe_series.dropna()
    pe = pe[pe > 0]
    if pe.empty or bond_hist is None or bond_hist.empty:
        return None, None, None
    b = bond_hist.set_index("date")["cn10y"].sort_index()
    # 把 PE 序列对齐到债券收益率日期（日频 PE 直接对齐；月频 PE 前向填充）
    pe_daily = pe.sort_index().reindex(b.index.union(pe.index)).ffill().reindex(b.index)
    erp = 100.0 / pe_daily - b
    erp = erp.dropna()
    if erp.empty:
        return None, None, None
    latest = round(float(erp.iloc[-1]), 2)
    pct, window = percentile_of_latest(erp)
    return latest, pct, window


def calc_tracking_error(etf_growth: pd.Series | None, index_close: pd.Series | None,
                        window: int = 250) -> float | None:
    """年化跟踪误差（%）= std(ETF 日增长率 − 指数日收益率) × √252 × 100（ETF_SKILL §2.1 / §7.2）。

    etf_growth: 基金日增长率（小数，已含分红调整，来自东财基金净值历史）；
    index_close: 指数收盘价序列。以近 window 个共同交易日计算；数据不足返回 None。
    """
    if etf_growth is None or index_close is None:
        return None
    idx = index_close.sort_index().pct_change()
    df = pd.concat([etf_growth.rename("etf"), idx.rename("idx")], axis=1).dropna().iloc[-window:]
    if len(df) < 20:
        return None
    te = (df["etf"] - df["idx"]).std() * (252 ** 0.5) * 100.0
    if math.isnan(te):
        return None
    return round(float(te), 3)


def calc_tracking_difference(etf_growth: pd.Series | None, index_close: pd.Series | None,
                             window: int = 250) -> float | None:
    """年化跟踪差异（%）= mean(ETF 日收益率 − 指数日收益率) × 250 × 100。

    与跟踪误差（std 口径）互补：负值代表 ETF 跑输指数。以近 window 个共同交易日计算；
    数据不足返回 None（报告标「数据缺失」）。
    """
    if etf_growth is None or index_close is None:
        return None
    idx = index_close.sort_index().pct_change()
    df = pd.concat([etf_growth.rename("etf"), idx.rename("idx")], axis=1).dropna().iloc[-window:]
    if len(df) < 20:
        return None
    td = (df["etf"] - df["idx"]).mean() * 250.0 * 100.0
    if math.isnan(td):
        return None
    return round(float(td), 3)


def calc_premium(price: float | None, nav: float | None) -> float | None:
    """溢价率 = (市价 − 单位净值) / 单位净值。溢价为正、折价为负。"""
    try:
        if price is None or nav is None or math.isnan(price) or math.isnan(nav) or nav <= 0:
            return None
        return round((price / nav - 1.0) * 100.0, 2)
    except Exception:
        return None


def rsi(close: pd.Series | None, period: int = 6) -> float | None:
    """RSI（通达信口径：SMA 平滑，alpha=1/period）。用于诊断表 RSI6 辅助止盈提示。"""
    if close is None:
        return None
    c = pd.to_numeric(close, errors="coerce").dropna().astype(float)
    if len(c) < period + 2:
        return None
    diff = c.diff().dropna()
    up = diff.clip(lower=0.0)
    down = (-diff).clip(lower=0.0)
    au = up.ewm(alpha=1.0 / period, adjust=False).mean().iloc[-1]
    ad = down.ewm(alpha=1.0 / period, adjust=False).mean().iloc[-1]
    if au + ad == 0:
        return 50.0
    return round(float(100.0 * au / (au + ad)), 2)


def rsi_zone(value: float | None) -> str | None:
    """RSI 分区（辅助止盈提示，不生成卖出指令）：>alert -> 'red'（标红），>warn -> 'yellow'（标黄）。"""
    from . import rules_config as RC
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
        v = float(value)
    except Exception:
        return None
    if v > RC.RSI["alert"]:
        return "red"
    if v > RC.RSI["warn"]:
        return "yellow"
    return None


def period_return(close: pd.Series | None, days: int = 20) -> float | None:
    """近 days 个交易日涨跌幅（%）。数据不足返回 None。"""
    if close is None:
        return None
    c = pd.to_numeric(close, errors="coerce").dropna().astype(float)
    if len(c) < days + 1:
        return None
    base = float(c.iloc[-days - 1])
    if base == 0:
        return None
    return round((float(c.iloc[-1]) / base - 1.0) * 100.0, 2)


def ma_position(close: pd.Series | None, window: int = 20) -> bool | None:
    """收盘价是否在近 window 日均线之上；数据不足返回 None。"""
    if close is None:
        return None
    c = pd.to_numeric(close, errors="coerce").dropna().astype(float)
    if len(c) < window:
        return None
    ma = float(c.iloc[-window:].mean())
    return bool(float(c.iloc[-1]) >= ma)


def relative_excess(close: pd.Series | None, bench_close: pd.Series | None,
                    days: int = 60) -> float | None:
    """近 days 个交易日相对基准的超额收益（百分点，ETF 涨幅 − 基准涨幅）。"""
    if close is None or bench_close is None:
        return None
    a = pd.to_numeric(close, errors="coerce").dropna().sort_index()
    b = pd.to_numeric(bench_close, errors="coerce").dropna().sort_index()
    df = pd.concat([a.rename("a"), b.rename("b")], axis=1).dropna()
    if len(df) < days + 1:
        return None
    a0, a1 = float(df["a"].iloc[-days - 1]), float(df["a"].iloc[-1])
    b0, b1 = float(df["b"].iloc[-days - 1]), float(df["b"].iloc[-1])
    if a0 == 0 or b0 == 0:
        return None
    return round(((a1 / a0 - 1.0) - (b1 / b0 - 1.0)) * 100.0, 2)


def pct_change(new: float | None, old: float | None) -> float | None:
    try:
        if new is None or old is None or old == 0:
            return None
        return round((new - old) / abs(old) * 100.0, 2)
    except Exception:
        return None
