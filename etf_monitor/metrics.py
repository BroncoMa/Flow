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
    口径：本地数据源只能拿到价格指数（不含股息再投资），口径见 TRACKING_INDEX_TYPE = "price"。
    """
    if etf_growth is None or index_close is None:
        return None
    idx = index_close.sort_index().pct_change()
    etf = etf_growth.sort_index()
    df = pd.concat([etf.rename("etf"), idx.rename("idx")], axis=1).dropna().iloc[-window:]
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
    数据不足返回 None（报告标「数据缺失」）。口径同样为价格指数（TRACKING_INDEX_TYPE）。
    """
    if etf_growth is None or index_close is None:
        return None
    idx = index_close.sort_index().pct_change()
    etf = etf_growth.sort_index()
    df = pd.concat([etf.rename("etf"), idx.rename("idx")], axis=1).dropna().iloc[-window:]
    if len(df) < 20:
        return None
    td = (df["etf"] - df["idx"]).mean() * 250.0 * 100.0
    if math.isnan(td):
        return None
    return round(float(td), 3)


def avg_amount_yi(hist: pd.DataFrame | None, window: int = 20) -> float | None:
    """近 window 日日均成交额（亿元）= mean(volume × close) / 1e8。

    要求 hist 的 volume 已由 datasource 统一换算为「份」（东财原始「手」×100）。
    数据不足 5 条返回 None（不推断）。
    """
    if hist is None or hist.empty or not {"volume", "close"}.issubset(hist.columns):
        return None
    amt = pd.to_numeric(hist["volume"], errors="coerce") * pd.to_numeric(hist["close"], errors="coerce")
    amt = amt.dropna()
    if len(amt) < 5:
        return None
    return round(float(amt.tail(window).mean()) / 1e8, 3)


def duplicate_map(closes: dict, corr_warn: float | None = None,
                  short_warn: float | None = None
                  ) -> tuple[dict[str, tuple[str, float]], dict[str, tuple[str, float]]]:
    """持仓两两相关性 -> (重复配置映射, 短周期观察映射)。

    重复配置以 250 日（长周期）相关性为主判据：短期同涨跌（60 日）不足以判定重复配置，
    只在 60 日相关性 > short_warn 时写入「仅观察」映射，不触发 P1 清仓。
    """
    warn = float(C.CORR_WARN if corr_warn is None else corr_warn)
    short = float(getattr(C, "CORR_SHORT_WARN", 0.95) if short_warn is None else short_warn)
    dup: dict[str, tuple[str, float]] = {}
    short_map: dict[str, tuple[str, float]] = {}
    keys = [k for k in closes if closes.get(k) is not None]
    for i in range(len(keys)):
        for j in range(i + 1, len(keys)):
            a, b = keys[i], keys[j]
            c250 = correlation(closes[a], closes[b], 250)
            if c250 is not None and c250 > warn:
                for x, y in ((a, b), (b, a)):
                    if x not in dup or c250 > dup[x][1]:
                        dup[x] = (y, c250)
                continue
            c60 = correlation(closes[a], closes[b], 60)
            if c60 is not None and c60 > short:
                for x, y in ((a, b), (b, a)):
                    if x not in short_map or c60 > short_map[x][1]:
                        short_map[x] = (y, c60)
    return dup, short_map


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


# ---------------------------------------------------------------------------
# 跨境 ETF 溢价分层与技术确认指标（rules_config.QDII_PREMIUM_FRAMEWORK / TECH_CONFIRM）
# ---------------------------------------------------------------------------
def ma_value(series: pd.Series | None, window: int = 20) -> float | None:
    """近 window 个有效观测的均值；数据不足返回 None。"""
    if series is None:
        return None
    c = pd.to_numeric(series, errors="coerce").dropna().astype(float)
    if len(c) < window or window <= 0:
        return None
    return round(float(c.iloc[-window:].mean()), 4)


def ma_slope_pct(series: pd.Series | None, window: int = 20, lookback: int = 5) -> float | None:
    """当前 MA(window) 相对 lookback 个交易日前 MA(window) 的变化率（%）。

    用于判断均线「走平/上行」：|斜率| ≤ 阈值视为走平。
    """
    if series is None:
        return None
    c = pd.to_numeric(series, errors="coerce").dropna().astype(float)
    if len(c) < window + lookback or window <= 0 or lookback <= 0:
        return None
    now = float(c.iloc[-window:].mean())
    prev = float(c.iloc[-window - lookback:-lookback].mean())
    if prev == 0:
        return None
    return round((now - prev) / abs(prev) * 100.0, 3)


def low_value(series: pd.Series | None, window: int = 60) -> float | None:
    """近 window 个交易日最低收盘价（前低技术位）；数据不足返回 None。"""
    if series is None:
        return None
    c = pd.to_numeric(series, errors="coerce").dropna().astype(float)
    if len(c) < window or window <= 0:
        return None
    return round(float(c.iloc[-window:].min()), 4)


def high_value(series: pd.Series | None, window: int = 120) -> float | None:
    """近 window 个交易日最高收盘价（前高阻力位）；数据不足返回 None。"""
    if series is None:
        return None
    c = pd.to_numeric(series, errors="coerce").dropna().astype(float)
    if len(c) < window or window <= 0:
        return None
    return round(float(c.iloc[-window:].max()), 4)


def prior_low(series: pd.Series | None, window: int = 20) -> float | None:
    """近 window 个交易日最低值（不含最新一根观测）→ 判定「仍在创新低 / 跌破近期低点」。

    与 low_value 的区别：low_value 含最新一日（今日新低即等于今日价），无法区分
    「刚创新低」与「守住前低」；这里剔除最新观测，最新值 ≤ 返回值即视为跌破/仍在下探。
    """
    if series is None:
        return None
    c = pd.to_numeric(series, errors="coerce").dropna().astype(float)
    if len(c) < window + 1 or window <= 0:
        return None
    return round(float(c.iloc[-(window + 1):-1].min()), 4)


def rsi_series(close: pd.Series | None, period: int = 14) -> pd.Series | None:
    """RSI 全序列（通达信 SMA 口径，alpha=1/period），与 rsi() 末值一致。"""
    if close is None:
        return None
    c = pd.to_numeric(close, errors="coerce").dropna().astype(float)
    if len(c) < period + 2:
        return None
    diff = c.diff()
    up = diff.clip(lower=0.0)
    down = (-diff).clip(lower=0.0)
    au = up.ewm(alpha=1.0 / period, adjust=False).mean()
    ad = down.ewm(alpha=1.0 / period, adjust=False).mean()
    rsi_v = pd.Series(50.0, index=c.index, dtype=float)
    denom = au + ad
    valid = denom > 0
    rsi_v.loc[valid] = 100.0 * au.loc[valid] / denom.loc[valid]
    rsi_v.iloc[:period] = float("nan")
    return rsi_v.round(2)


def oversold_rebound(close: pd.Series | None, period: int = 14,
                     oversold: float = 40.0, rebound: float = 50.0,
                     lookback: int = 60) -> bool | None:
    """近 lookback 根 K 线内是否出现「RSI 先 <oversold，之后回升 >rebound」的反转确认。

    返回 None 表示数据不足（不推断）；True/False 为明确判定。
    """
    from . import rules_config as RC
    r = rsi_series(close, period)
    if r is None:
        return None
    cfg = RC.TECH_CONFIRM
    period = int(period if period != 14 else cfg["rsi_period"])
    oversold = float(oversold if oversold != 40.0 else cfg["rsi_oversold"])
    rebound = float(rebound if rebound != 50.0 else cfg["rsi_rebound"])
    lookback = int(lookback if lookback != 60 else cfg["rsi_lookback"])
    window = r.dropna().tail(lookback)
    if len(window) < period + 3:
        return None
    seen_oversold = False
    for v in window:
        if v < oversold:
            seen_oversold = True
        elif seen_oversold and v > rebound:
            return True
    return False


def rsi_framework_state(close: pd.Series | None, period: int = 14,
                        oversold: float = 40.0, rebound: float = 40.0,
                        zone_low: float = 50.0, zone_high: float = 60.0,
                        lookback: int = 15, fade_max_days: int = 5,
                        fade_below: float = 50.0) -> dict:
    """行业主题 ETF 的 RSI14 状态：超卖回升（买①）与 50~60 修复后拐头向下（卖②）。

    - rebounded：近 lookback 曾跌破 oversold，当前 ≥rebound 且高于前值（回升确认）；
    - fade：近 lookback 曾进入 [zone_low, zone_high]（回升至 50~60），最近一次在区间内
      不超过 fade_max_days 日，且当前跌破 fade_below 并低于前值（拐头向下）。
    数据不足一律返回 None（不推断）。
    """
    out = {
        "sufficient": False, "rsi": None, "rsi_prev": None,
        "recent_min": None, "recent_max": None,
        "rebounded": None, "fade": None,
    }
    r = rsi_series(close, period)
    if r is None:
        return out
    rr = r.dropna()
    if len(rr) < 3:
        return out
    out["sufficient"] = True
    last = float(rr.iloc[-1])
    prev = float(rr.iloc[-2])
    win = rr.tail(max(int(lookback), 3))
    out["rsi"] = round(last, 2)
    out["rsi_prev"] = round(prev, 2)
    out["recent_min"] = round(float(win.min()), 2)
    out["recent_max"] = round(float(win.max()), 2)
    out["rebounded"] = bool(
        float(win.min()) < float(oversold) and last >= float(rebound) and last > prev
    )
    fade = False
    if last < float(fade_below) and last < prev:
        enter_idx = None
        for i in range(len(win) - 1, -1, -1):
            v = float(win.iloc[i])
            if float(zone_low) <= v <= float(zone_high):
                enter_idx = i
                break
        if enter_idx is not None:
            if (len(win) - 1 - enter_idx) <= int(fade_max_days):
                fade = True
    out["fade"] = bool(fade)
    return out


def premium_series(close: pd.Series | None, nav: pd.Series | None) -> pd.Series | None:
    """按各价格交易日「当时可得的最新单位净值」计算历史溢价率序列（%）。

    nav 前向填充（ffill）以复现 QDII 净值滞后 T-1/T-2 的真实可观测口径，
    与 pipeline 中 calc_premium(price, nav) 保持一致。
    """
    if close is None or nav is None:
        return None
    p = pd.to_numeric(close, errors="coerce").dropna().astype(float)
    n = pd.to_numeric(nav, errors="coerce").dropna().astype(float)
    if p.empty or n.empty:
        return None
    p = p.sort_index()
    n = n.sort_index()
    # 净值序列可能未带日期索引（如离线构造），按位置顺序借用价格日期轴
    if not isinstance(n.index, pd.DatetimeIndex) and isinstance(p.index, pd.DatetimeIndex):
        try:
            n.index = pd.to_datetime(n.index)
        except Exception:
            n.index = p.index[:len(n)]
    n_ffill = n.reindex(p.index, method="ffill")
    prem = (p / n_ffill - 1.0) * 100.0
    return prem.replace([float("inf"), float("-inf")], float("nan")).dropna().round(4)


def percentile_value(series: pd.Series | None, q: float, window: int = 250) -> float | None:
    """近 window 个观测的 q 分位数值（0~100，如 q=20 为 20 分位）；数据不足返回 None。"""
    if series is None:
        return None
    s = pd.to_numeric(series, errors="coerce").dropna().astype(float).tail(window)
    if len(s) < 20:
        return None
    return round(float(s.quantile(q / 100.0)), 4)


def percentile_rank(series: pd.Series | None, window: int = 250) -> float | None:
    """最新值在近 window 个观测中的分位排名（0~100，100 为最高）；数据不足返回 None。"""
    if series is None:
        return None
    s = pd.to_numeric(series, errors="coerce").dropna().astype(float).tail(window)
    if len(s) < 20:
        return None
    return round(float((s <= s.iloc[-1]).mean() * 100.0), 2)


# ---------------------------------------------------------------------------
# 汇率与实时 IOPV 估算（lag=0 口径，经本地 250 日净值-指数相关性 0.93~0.99 实证）
# ---------------------------------------------------------------------------
def _to_daily_series(obj: pd.Series | None) -> pd.Series | None:
    if obj is None:
        return None
    s = pd.to_numeric(obj, errors="coerce").dropna().astype(float)
    if not isinstance(s.index, pd.DatetimeIndex):
        try:
            s.index = pd.to_datetime(s.index)
        except Exception:
            return None
    return s.sort_index()


def calc_premium_iopv(price: float | None, iopv: float | None) -> float | None:
    """相对估算 IOPV 的溢价率（%）；任一缺失或 IOPV<=0 返回 None。"""
    try:
        if price is None or iopv is None or iopv <= 0 or pd.isna(price) or pd.isna(iopv):
            return None
        return round((float(price) / float(iopv) - 1.0) * 100.0, 4)
    except Exception:
        return None


def iopv_series(close: pd.Series | None, nav: pd.Series | None,
                index_close: pd.Series | None, fx_rate: pd.Series | None = None) -> tuple[pd.Series | None, pd.Series | None]:
    """重建历史 IOPV 与同口径溢价序列（%）。

    iopv[t] = nav[最近可得净值日 d] × Π_{k=d+1..t} (1 + idx_ret[k]) × (fx[k]/fx[k-1])
    指数日收益率按精确日期对齐（海外休市日不插值、不推断）；
    汇率用 ffill 覆盖外币休市日（沿用上一中间价）。
    返回 (iopv, premium)。
    """
    p = _to_daily_series(close)
    n = _to_daily_series(nav)
    ic = _to_daily_series(index_close)
    fx = _to_daily_series(fx_rate)
    if p is None or n is None or ic is None or p.empty or n.empty or ic.empty:
        return None, None
    idx_on_p = ic.reindex(p.index)  # 精确匹配，不用 ffill 制造虚假 0 收益
    fx_on_p = fx.reindex(p.index, method="ffill").ffill() if fx is not None and not fx.empty else pd.Series(1.0, index=p.index)
    idx_ret = idx_on_p.pct_change(fill_method=None)
    fx_ret = fx_on_p.pct_change(fill_method=None).fillna(0.0)
    cny_ret = (1.0 + idx_ret) * (1.0 + fx_ret) - 1.0
    cum = (1.0 + cny_ret.fillna(0.0)).cumprod()

    # 每个交易日 t 对应的最近可得净值日 d（nav 的日期 <= t）
    pos = n.index.searchsorted(p.index, side="right") - 1
    anchor = pd.DatetimeIndex([n.index[i] if i >= 0 else p.index[j] for j, i in enumerate(pos)])
    cum_anchor = cum.reindex(anchor, method="ffill").to_numpy()
    nav_avail = n.reindex(p.index, method="ffill").to_numpy()
    ok = (pos >= 0) & idx_on_p.notna().to_numpy() & pd.notna(cum_anchor)
    iopv = pd.Series(
        [nav_avail[j] * cum.iloc[j] / cum_anchor[j] if ok[j] else float("nan") for j in range(len(p))],
        index=p.index,
    ).replace([float("inf"), float("-inf")], float("nan")).dropna().round(6)
    prem = ((p.reindex(iopv.index) / iopv - 1.0) * 100.0).replace(
        [float("inf"), float("-inf")], float("nan")).dropna().round(4)
    return iopv, prem


def estimate_iopv_live(nav_last: float | None, nav_date: pd.Timestamp | None,
                       index_close: pd.Series | None, fx_rate: pd.Series | None,
                       as_of: pd.Timestamp | None, max_gap_pct: float = 5.0) -> dict:
    """从最新可得净值出发，累加 nav_date 之后至 as_of 的人民币折算指数收益，估算实时 IOPV。

    nav_last: 最新可得单位净值（对应 nav_date 当日指数收盘）
    index_close: 跟踪指数收盘序列（DatetimeIndex）
    fx_rate: 外币兑人民币中间价序列（DatetimeIndex，单位统一为比率即可，如每 100 外币）
    as_of: 目标行情日
    返回 dict(iopv, iopv_date, index_ret_pct, fx_ret_pct, days, quality)；数据不足或偏离超限时 iopv=None。
    iopv_date 为最后使用的指数日（无增量时为 nav_date）；若晚于行情日，仅作参考、不用于当日溢价。
    """
    out = {"iopv": None, "iopv_date": None, "index_ret_pct": None, "fx_ret_pct": None, "days": 0, "quality": "missing"}
    if nav_last is None or nav_date is None or as_of is None or pd.isna(nav_last) or nav_last <= 0:
        return out
    ic = _to_daily_series(index_close)
    fx = _to_daily_series(fx_rate)
    nav_date = pd.Timestamp(nav_date)
    as_of = pd.Timestamp(as_of)
    if nav_date > as_of:
        return {**out, "quality": "future_nav"}
    if ic is None or ic.empty:
        return out
    # 仅当指数在 nav_date 之后有更新时才产生实时估算增量
    new_idx = ic[(ic.index > nav_date) & (ic.index <= as_of)]
    idx_base = ic[ic.index <= nav_date]
    if idx_base.empty:
        return out
    base_idx = float(idx_base.iloc[-1])
    fx_base = float(fx[fx.index <= nav_date].iloc[-1]) if (fx is not None and not fx.empty and not fx[fx.index <= nav_date].empty) else None
    factor = 1.0
    prev_idx, prev_fx = base_idx, fx_base
    last_idx_ret, last_fx_ret = None, None
    used_days = 0
    for d, v in new_idx.items():
        ir = float(v) / prev_idx - 1.0 if prev_idx > 0 else None
        if ir is None:
            return out
        fr = (float(fx.loc[:d].iloc[-1]) / prev_fx - 1.0) if (fx is not None and prev_fx and prev_fx > 0 and not fx.loc[:d].empty) else None
        if fr is None:
            return out
        factor *= (1.0 + ir) * (1.0 + fr)
        prev_idx, prev_fx = float(v), float(fx.loc[:d].iloc[-1])
        last_idx_ret, last_fx_ret = ir * 100.0, fr * 100.0
        used_days += 1
    iopv = float(nav_last) * factor
    gap = (iopv / float(nav_last) - 1.0) * 100.0
    if abs(gap) > max_gap_pct:
        return {**out, "quality": "invalid", "days": used_days}
    return {
        "iopv": round(iopv, 6),
        "iopv_date": new_idx.index.max().strftime("%Y-%m-%d") if used_days > 0 else nav_date.strftime("%Y-%m-%d"),
        "index_ret_pct": round(last_idx_ret, 4) if last_idx_ret is not None else None,
        "fx_ret_pct": round(last_fx_ret, 4) if last_fx_ret is not None else None,
        "days": used_days,
        "quality": "ok" if used_days > 0 else "same_day",
    }


def gold_stabilize_signal(df: pd.DataFrame | None, days: int = 3, up_pct: float = 1.0,
                          drop_pct: float = -2.0, vol_window: int = 20,
                          vol_ratio: float = 1.2) -> dict:
    """金价「企稳」与「放量下跌」信号（纯函数，输入含 date/close[/open/volume] 的日线）。

    企稳需同时满足：
      - 连续 days 个交易日收盘价不再创新低（每日收盘 ≥ 截至前一日的区间最低收盘）；
      - 最近一日涨幅 > up_pct(%) 且为阳线（有 open 列时要求 close > open）。
    下跌放量：最近一日跌幅 ≤ drop_pct(%) 且当日成交量 ≥ vol_ratio × 近 vol_window 日均量。
    无成交量列或全 0 时 volume_ok=None，不推断放量；数据不足时 sufficient=False。
    """
    out = {
        "sufficient": False, "date": None, "close": None,
        "daily_chg_pct": None, "volume_ratio": None, "volume_ok": None,
        "no_new_low": None, "bullish_confirm": None, "stabilized": None,
        "big_drop": None, "big_drop_volume": None,
    }
    if df is None or df.empty or "close" not in df.columns:
        return out
    d = df.copy()
    d["close"] = pd.to_numeric(d["close"], errors="coerce")
    d = d.dropna(subset=["close"]).reset_index(drop=True)
    min_len = max(days + 10, vol_window // 2)
    if len(d) < min_len:
        return out
    close = d["close"].astype(float)
    last, prev = float(close.iloc[-1]), float(close.iloc[-2])
    if prev <= 0:
        return out
    chg = (last / prev - 1.0) * 100.0
    out["daily_chg_pct"] = round(chg, 4)
    out["close"] = round(last, 4)
    if "date" in d.columns:
        out["date"] = str(d["date"].iloc[-1])[:10]

    # 连续 days 日收盘不创新低：逐日比较「当日收盘」与「截至前一日的近60日最低收盘」
    look = min(60, len(d))
    no_new_low = True
    for i in range(len(d) - days, len(d)):
        hist_low = float(close.iloc[max(0, i - look):i].min())
        if float(close.iloc[i]) < hist_low:
            no_new_low = False
            break
    out["no_new_low"] = no_new_low

    bullish = chg > up_pct
    if "open" in d.columns:
        op = pd.to_numeric(d["open"], errors="coerce").iloc[-1]
        if pd.notna(op):
            bullish = bullish and last > float(op)
    out["bullish_confirm"] = bool(bullish)
    out["stabilized"] = bool(no_new_low and bullish)

    big_drop = chg <= drop_pct
    out["big_drop"] = bool(big_drop)
    if "volume" in d.columns:
        vol = pd.to_numeric(d["volume"], errors="coerce").fillna(0.0).astype(float)
        base = float(vol.iloc[-vol_window - 1:-1].mean()) if len(vol) > vol_window else float(vol.mean())
        if base > 0:
            vr = float(vol.iloc[-1]) / base
            out["volume_ratio"] = round(vr, 3)
            out["volume_ok"] = vr >= vol_ratio
    out["big_drop_volume"] = bool(big_drop and out["volume_ok"] is True)
    out["sufficient"] = True
    return out


def share_flow_signals(shares_df, nav_price=None, ease_wan: float = 1000.0,
                       accel_wan: float = 5000.0, short_window: int = 5,
                       long_window: int = 20) -> dict:
    """由上交所 ETF 日频份额推算净申赎资金流（万元；正=净申购，负=净赎回）。

    口径：Δ份额 × 最新单位净值 ≈ 当日净申赎金额（近似值，不含分红再投/折算影响）。
    - flow_eased（买点条件）：单日净赎回收窄至 ≤ ease_wan 万元，或最近 2 日连续净申购；
    - flow_accel（卖点条件）：单日净赎回 > accel_wan 万元，或近 short_window 日净流出较前
      short_window 日扩大 ≥ accel_wan 万元。
    缺少份额序列或净值时一律不推断（对应字段为 None）。
    """
    out = {
        "sufficient": False, "flow_date": None, "share_latest": None,
        "flow_1d_wan": None, "flow_5d_wan": None, "flow_prev5_wan": None,
        "flow_20d_wan": None, "share_ytd_chg_pct": None,
        "flow_eased": None, "flow_accel": None,
        "inflow_streak_days": None, "outflow_streak_days": None,
    }
    if shares_df is None or getattr(shares_df, "empty", True):
        return out
    if not {"date", "shares"} <= set(shares_df.columns):
        return out
    px = pd.to_numeric(pd.Series([nav_price]), errors="coerce").iloc[0] if nav_price is not None else None
    if px is None or pd.isna(px) or float(px) <= 0:
        return out
    d = shares_df[["date", "shares"]].copy()
    d["date"] = pd.to_datetime(d["date"], errors="coerce")
    d["shares"] = pd.to_numeric(d["shares"], errors="coerce")
    d = d.dropna().drop_duplicates("date").sort_values("date").reset_index(drop=True)
    if len(d) < 2:
        return out
    sh = d["shares"].astype(float)
    amt_wan = sh.diff() * float(px) / 10000.0
    out["sufficient"] = True
    out["flow_date"] = d["date"].iloc[-1].strftime("%Y-%m-%d")
    out["share_latest"] = round(float(sh.iloc[-1]), 2)
    out["flow_1d_wan"] = round(float(amt_wan.iloc[-1]), 2)
    if len(amt_wan) >= short_window:
        out["flow_5d_wan"] = round(float(amt_wan.iloc[-short_window:].sum()), 2)
    if len(amt_wan) >= short_window * 2:
        out["flow_prev5_wan"] = round(
            float(amt_wan.iloc[-short_window * 2:-short_window].sum()), 2
        )
    if len(amt_wan) >= long_window:
        out["flow_20d_wan"] = round(float(amt_wan.iloc[-long_window:].sum()), 2)
    # 连续净申购天数（份额逐日递增；用于行业主题框架「资金净流入持续」判定）
    ds_diff = sh.diff()
    streak = 0
    for v in reversed(ds_diff.iloc[1:].tolist()):
        if v is not None and not pd.isna(v) and float(v) > 0:
            streak += 1
        else:
            break
    out["inflow_streak_days"] = int(streak)
    # 连续净赎回天数（份额逐日递减；用于蓝筹宽基框架「资金净流入趋势逆转」判定）
    out_streak = 0
    for v in reversed(ds_diff.iloc[1:].tolist()):
        if v is not None and not pd.isna(v) and float(v) < 0:
            out_streak += 1
        else:
            break
    out["outflow_streak_days"] = int(out_streak)
    year = int(d["date"].iloc[-1].year)
    prev_year = d[d["date"].dt.year < year]
    if not prev_year.empty:
        base = float(prev_year["shares"].iloc[-1])
        if base > 0:
            out["share_ytd_chg_pct"] = round((float(sh.iloc[-1]) / base - 1.0) * 100.0, 2)
    out["flow_eased"] = bool(
        float(amt_wan.iloc[-1]) >= -ease_wan or bool((sh.diff().iloc[-2:] > 0).all())
    )
    accel = float(amt_wan.iloc[-1]) < -accel_wan
    if not accel and len(amt_wan) >= short_window * 2:
        cur5 = float(amt_wan.iloc[-short_window:].sum())
        prev5 = float(amt_wan.iloc[-short_window * 2:-short_window].sum())
        accel = cur5 < 0 and cur5 < prev5 - accel_wan
    out["flow_accel"] = bool(accel) if len(amt_wan) >= short_window else None
    return out


def main_flow_signals(flow_df=None, short_window: int = 5, long_window: int = 10,
                      tiny_outflow_wan: float = 500.0, accel_1d_wan: float = 3000.0,
                      inflow_streak_min: int = 2) -> dict:
    """由东财 ETF 逐日主力资金净流入推算买卖点信号（万元；正=净流入，负=净流出）。

    口径：二级市场主力资金（超大单+大单）订单流，非申赎份额；金额已由元换算为万元。
    - flow_eased（买①）：单日净流出收窄至 ≤ tiny_outflow_wan 万元（含净流入），
      或连续 ≥ inflow_streak_min 日净流入；
    - flow_accel（卖②）：单日净流出 > accel_1d_wan 万元，或近 short_window 日净流出
      较前 short_window 日重新扩大（当期 < 0 且比前值更负）。
    缺序列一律返回 None（不推断）。
    """
    out = {
        "sufficient": False, "flow_date": None,
        "flow_1d_wan": None, "flow_5d_wan": None, "flow_prev5_wan": None,
        "flow_10d_wan": None, "inflow_streak_days": None, "outflow_streak_days": None,
        "flow_eased": None, "flow_accel": None,
    }
    if flow_df is None or getattr(flow_df, "empty", True):
        return out
    if not {"date", "main_net"} <= set(flow_df.columns):
        return out
    d = flow_df[["date", "main_net"]].copy()
    d["date"] = pd.to_datetime(d["date"], errors="coerce")
    d["main_net"] = pd.to_numeric(d["main_net"], errors="coerce")
    d = d.dropna().drop_duplicates("date").sort_values("date").reset_index(drop=True)
    if d.empty:
        return out
    wan = d["main_net"].astype(float) / 10000.0
    vals = [float(x) for x in wan.tolist()]
    out["sufficient"] = True
    out["flow_date"] = d["date"].iloc[-1].strftime("%Y-%m-%d")
    out["flow_1d_wan"] = round(vals[-1], 2)
    if len(vals) >= short_window:
        out["flow_5d_wan"] = round(sum(vals[-short_window:]), 2)
    if len(vals) >= short_window * 2:
        out["flow_prev5_wan"] = round(sum(vals[-short_window * 2:-short_window]), 2)
    if len(vals) >= long_window:
        out["flow_10d_wan"] = round(sum(vals[-long_window:]), 2)
    inflow = 0
    for v in reversed(vals):
        if v > 0:
            inflow += 1
        else:
            break
    out["inflow_streak_days"] = int(inflow)
    outflow = 0
    for v in reversed(vals):
        if v < 0:
            outflow += 1
        else:
            break
    out["outflow_streak_days"] = int(outflow)
    out["flow_eased"] = bool(vals[-1] >= -float(tiny_outflow_wan) or inflow >= int(inflow_streak_min))
    accel = vals[-1] < -float(accel_1d_wan)
    if not accel and len(vals) >= short_window * 2:
        cur5 = sum(vals[-short_window:])
        prev5 = sum(vals[-short_window * 2:-short_window])
        accel = cur5 < 0 and cur5 < prev5
    out["flow_accel"] = bool(accel)
    return out


def cash_yield_signals(nav_series=None, repo_rate: float | None = None,
                       short_window: int = 20, long_window: int = 60,
                       year_window: int = 250, shock_pct: float = -0.20) -> dict:
    """类现金 ETF（短融 511360）收益/风险信号：年化 carry、信用冲击、与回购基准利差。

    - 年化收益 = (末值/期初)^(250/窗口) - 1，基于单位净值（含分红再投的 growth 已体现在净值）；
    - 最差单日取近 year_window 个交易日净值涨跌幅最小值；
    - 信用冲击：最差单日 ≤ shock_pct（如 -0.20%，参考永煤事件短端瞬时冲击量级）；
    - 回购利差 = 短窗口年化(%) − repo_rate(%)，单位 bp。
    数据不足/缺失一律返回 None，不推断。
    """
    out = {
        "sufficient": False,
        "yield_short_ann": None, "yield_long_ann": None, "yield_year_ann": None,
        "repo_rate": None, "carry_spread_bp": None,
        "worst_day_pct": None, "worst_day_date": None,
        "credit_shock": None, "days": 0,
    }
    if nav_series is None:
        return out
    s = pd.Series(nav_series).copy()
    if not isinstance(s.index, pd.DatetimeIndex):
        try:
            s.index = pd.to_datetime(s.index)
        except Exception:
            return out
    s = pd.to_numeric(s, errors="coerce").dropna().astype(float).sort_index()
    s = s[~s.index.duplicated(keep="last")]
    if len(s) < short_window + 1 or float(s.iloc[0]) <= 0:
        return out
    out["sufficient"] = True
    out["days"] = int(len(s))

    def _ann(w: int):
        if len(s) < w + 1 or float(s.iloc[-1 - w]) <= 0:
            return None
        return round(((float(s.iloc[-1]) / float(s.iloc[-1 - w])) ** (250.0 / w) - 1.0) * 100.0, 3)

    out["yield_short_ann"] = _ann(short_window)
    out["yield_long_ann"] = _ann(long_window)
    out["yield_year_ann"] = _ann(year_window)
    tail = s.iloc[-(year_window + 1):] if len(s) > year_window else s
    daily = tail.pct_change().dropna()
    if not daily.empty:
        idx = daily.idxmin()
        out["worst_day_pct"] = round(float(daily.min()) * 100.0, 3)
        out["worst_day_date"] = idx.strftime("%Y-%m-%d")
        out["credit_shock"] = bool(float(daily.min()) * 100.0 <= float(shock_pct))
    rr = pd.to_numeric(pd.Series([repo_rate]), errors="coerce").iloc[0] if repo_rate is not None else None
    if rr is not None and not pd.isna(rr):
        out["repo_rate"] = round(float(rr), 3)
        if out["yield_short_ann"] is not None:
            out["carry_spread_bp"] = round((out["yield_short_ann"] - float(rr)) * 100.0, 1)
    return out
