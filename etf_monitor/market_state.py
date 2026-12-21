"""市场状态模块（三势战法量化标准，规则见 rules_config.MARKET_STATE）。

输入：上证指数日线（date/open/high/low/close，按时间升序）。
输出：
- ret30 = (今收 / 30日前收 − 1) × 100
- amp30 = (近30日最高 − 近30日最低) / 30日前收 × 100
- ret60 = (今收 / 60日前收 − 1) × 100
- 状态标签 + 操作建议（仅作提示，不构成买卖指令）
"""

from __future__ import annotations

import pandas as pd

from . import rules_config as RC


def evaluate(hist: pd.DataFrame | None) -> dict:
    """根据上证指数日线计算市场状态；数据不足返回 ok=False。"""
    cfg = RC.MARKET_STATE
    if hist is None or hist.empty or "close" not in hist.columns:
        return {"ok": False, "label": "数据缺失", "advice": "需人工确认", "note": "上证指数日线数据缺失"}
    df = hist.copy()
    df["date"] = pd.to_datetime(df["date"])
    df = df.dropna(subset=["close"]).sort_values("date").reset_index(drop=True)
    if len(df) < 61 or "high" not in df.columns or "low" not in df.columns:
        return {"ok": False, "label": "数据缺失", "advice": "需人工确认", "note": "上证指数日线不足 61 个交易日"}

    close = df["close"].astype(float)
    high = df["high"].astype(float)
    low = df["low"].astype(float)
    today = float(close.iloc[-1])
    base30 = float(close.iloc[-31])   # 30 个交易日前收盘
    base60 = float(close.iloc[-61])   # 60 个交易日前收盘
    ret30 = round((today / base30 - 1.0) * 100.0, 2)
    amp30 = round((float(high.iloc[-30:].max()) - float(low.iloc[-30:].min())) / base30 * 100.0, 2)
    ret60 = round((today / base60 - 1.0) * 100.0, 2)

    hits: dict[str, bool] = {
        "down": ret60 <= cfg["ret60_max"],
        "up": ret30 >= cfg["ret30_min"],
        "range": amp30 <= cfg["amp30_max"],
    }
    state = next((k for k in cfg["priority"] if hits.get(k)), "neutral")
    st = cfg["states"][state]
    return {
        "ok": True,
        "index_name": cfg["index_name"],
        "date": df["date"].iloc[-1].strftime("%Y-%m-%d"),
        "close": round(today, 2),
        "ret30": ret30,
        "amp30": amp30,
        "ret60": ret60,
        "state": state,
        "label": st["label"],
        "advice": st["advice"],
        "note": "仅作配置提示，不构成买卖指令",
    }
