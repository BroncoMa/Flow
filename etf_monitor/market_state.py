"""市场状态模块（三势战法量化标准 + 多指数加权，规则见 rules_config.MARKET_STATE）。

输入：主指数日线（默认上证指数）+ 可选其它指数日线（沪深300/创业板指等，date/high/low/close）。
输出（在可得指数间按权重归一化后加权）：
- ret30 = (今收 / 30日前收 − 1) × 100
- amp30 = (近30日最高 − 近30日最低) / 30日前收 × 100
- ret60 = (今收 / 60日前收 − 1) × 100
- 状态标签 + 操作建议（仅作提示，不构成买卖指令）

「下跌优先」需确认：下跌指数权重占比过半，或连续 down_confirm.min_days 个刷新日命中；
首个刷新日命中但未确认时，状态记为「状态未明确」，不切换防御。
缺失指数不推断（权重不参与归一化，并在结果中列明）。
"""

from __future__ import annotations

import pandas as pd

from . import rules_config as RC


def _metrics(hist: pd.DataFrame | None, cfg: dict) -> dict | None:
    """单个指数的 ret30 / amp30 / ret60；数据不足 61 根或缺高低价返回 None。"""
    if hist is None or hist.empty or "close" not in hist.columns:
        return None
    df = hist.copy()
    df["date"] = pd.to_datetime(df["date"])
    df = df.dropna(subset=["close"]).sort_values("date").reset_index(drop=True)
    if len(df) < 61 or "high" not in df.columns or "low" not in df.columns:
        return None
    close = df["close"].astype(float)
    high = df["high"].astype(float)
    low = df["low"].astype(float)
    today = float(close.iloc[-1])
    base30 = float(close.iloc[-31])
    base60 = float(close.iloc[-61])
    if base30 == 0 or base60 == 0:
        return None
    ret30 = round((today / base30 - 1.0) * 100.0, 2)
    amp30 = round((float(high.iloc[-30:].max()) - float(low.iloc[-30:].min())) / base30 * 100.0, 2)
    ret60 = round((today / base60 - 1.0) * 100.0, 2)
    return {
        "date": df["date"].iloc[-1].strftime("%Y-%m-%d"),
        "close": round(today, 2),
        "ret30": ret30,
        "amp30": amp30,
        "ret60": ret60,
    }


def evaluate(hist: pd.DataFrame | None, extras: dict | None = None,
             prev: dict | None = None, cfg: dict | None = None) -> dict:
    """计算市场状态；extras 为 {symbol: 日线} 的其它指数，prev 为上一次结果（用于下跌确认）。"""
    cfg = dict(RC.MARKET_STATE if cfg is None else cfg)
    prev = prev if isinstance(prev, dict) else {}
    index_cfg = cfg.get("indices") or [{
        "symbol": cfg.get("index_symbol", "sh000001"),
        "name": cfg.get("index_name", "上证指数"),
        "weight": 1.0,
    }]
    frames: dict[str, pd.DataFrame] = {}
    if hist is not None:
        frames[index_cfg[0]["symbol"]] = hist
    for sym, df in (extras or {}).items():
        if df is not None and sym not in frames:
            frames[sym] = df

    comps: list[dict] = []
    missing: list[str] = []
    for it in index_cfg:
        m = _metrics(frames.get(it["symbol"]), cfg)
        if m is None:
            missing.append(it["name"])
            continue
        comp = dict(m)
        comp.update({"symbol": it["symbol"], "name": it["name"], "weight": float(it["weight"])})
        comp["down"] = comp["ret60"] <= cfg["ret60_max"]
        comps.append(comp)

    if not comps:
        return {
            "ok": False, "label": "数据缺失", "advice": "需人工确认",
            "note": "可用指数日线不足 61 个交易日，不推断", "missing": missing,
            "components": [],
        }

    wsum = sum(c["weight"] for c in comps) or 1.0
    ret30 = round(sum(c["ret30"] * c["weight"] for c in comps) / wsum, 2)
    amp30 = round(sum(c["amp30"] * c["weight"] for c in comps) / wsum, 2)
    ret60 = round(sum(c["ret60"] * c["weight"] for c in comps) / wsum, 2)
    down_share = round(sum(c["weight"] for c in comps if c["down"]) / wsum, 3)

    conf = cfg.get("down_confirm") or {}
    min_days = max(int(conf.get("min_days", 2)), 1)
    share_req = float(conf.get("weight_share", 0.5))
    down_hit = ret60 <= cfg["ret60_max"]
    prev_days = int(prev.get("down_days") or 0)
    down_days = (prev_days + 1) if down_hit else 0
    down_confirmed = bool(down_hit and (down_share >= share_req or down_days >= min_days))

    hits = {
        "down": down_confirmed,
        "up": ret30 >= cfg["ret30_min"],
        "range": amp30 <= cfg["amp30_max"],
    }
    if down_hit and not down_confirmed:
        state = "neutral"
    else:
        state = next((k for k in cfg["priority"] if hits.get(k)), "neutral")
    st = cfg["states"][state]

    note = "仅作配置提示，不构成买卖指令"
    if down_hit and not down_confirmed:
        note = (
            f"加权60日跌幅 {ret60:+.2f}% 已触及 {cfg['ret60_max']:.0f}%，但下跌确认不足"
            f"（连续 {down_days}/{min_days} 个刷新日、下跌指数权重 {down_share:.0%} < {share_req:.0%}），"
            "暂不切换防御；" + note
        )
    elif missing:
        note = f"缺失指数未参与加权：{'、'.join(missing)}；" + note

    return {
        "ok": True,
        "index_name": cfg.get("index_name", "多指数加权"),
        "date": max(c["date"] for c in comps),
        "close": comps[0]["close"],
        "ret30": ret30,
        "amp30": amp30,
        "ret60": ret60,
        "state": state,
        "label": st["label"],
        "advice": st["advice"],
        "note": note,
        "down_days": down_days,
        "down_weight_share": down_share,
        "components": comps,
        "missing": missing,
    }
