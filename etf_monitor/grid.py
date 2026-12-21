"""网格交易参考模块（参数化：基准价 ±20%、10 份；支持单只 grid_up_pct / grid_down_pct 覆盖）。

- 全局默认在 rules_config.GRID（range_pct=20、levels=10）；
- 单只标的可在配置表填写 grid_up_pct / grid_down_pct（>0 生效，否则继承全局）；
  例如创业板/科创等可设 8%，红利/中证500 可设 5%。
仅生成网格参考价位（下一买入/卖出价、当前档位），不自动生成买卖指令。
"""

from __future__ import annotations

import math

import pandas as pd

from . import rules_config as RC


def _pct_or_none(v) -> float | None:
    try:
        if v is None or pd.isna(v):
            return None
        f = float(v)
        return f if f > 0 else None
    except Exception:
        return None


def build_grid(diag: pd.DataFrame, range_pct: float | None = None, levels: int | None = None,
               base_price: float | None = None) -> pd.DataFrame:
    """为每只标的生成网格参考。

    参数（None 时取 rules_config.GRID）：
    - range_pct: 全局基准价上下浮动百分比（默认 ±20%）
    - levels: 网格份数（默认 10 份）
    - base_price: 全局基准价覆盖（默认 None → 各标的最新价）
    单只覆盖：diag 行的 grid_up_pct / grid_down_pct（>0 时优先于全局 range_pct）。
    """
    cfg = RC.GRID
    rng = float(cfg["range_pct"] if range_pct is None else range_pct)
    n = int(cfg["levels"] if levels is None else levels)
    min_lot = int(cfg.get("min_lot") or 100)
    base_cfg = cfg.get("base_price") if base_price is None else base_price
    cols = [
        "代码", "名称", "基准价", "下沿", "上沿", "上沿%", "下沿%", "每格步长%", "当前档位",
        "下一买入价", "下一卖出价", "每份份数", "每份金额",
    ]
    rows: list[dict] = []
    if diag is None or diag.empty or n <= 0 or rng <= 0:
        return pd.DataFrame(columns=cols)
    for r in diag.to_dict("records"):
        price = r.get("price")
        try:
            price = float(price)
        except Exception:
            continue
        if not price or math.isnan(price) or price <= 0:
            continue
        up_pct = _pct_or_none(r.get("grid_up_pct")) or rng
        down_pct = _pct_or_none(r.get("grid_down_pct")) or rng
        base = float(base_cfg) if base_cfg else price
        low = base * (1.0 - down_pct / 100.0)
        high = base * (1.0 + up_pct / 100.0)
        span = high - low
        step = span / n if n > 0 else 0.0
        # 当前档位：0=下沿，n=上沿
        pos = int((price - low) // step) if step > 0 else 0
        pos = max(0, min(n, pos))
        # 下一买入价 / 下一卖出价：以当前价为中心，取下方/上方最近一条网格线
        k_below = max(0, int(math.floor((price - low) / step)) if step > 0 else 0)
        k_above = min(n, int(math.ceil((price - low) / step)) if step > 0 else n)
        buy_price = low + k_below * step
        if abs(buy_price - price) < 1e-9 and k_below > 0:
            buy_price = low + (k_below - 1) * step
        sell_price = low + k_above * step
        if abs(sell_price - price) < 1e-9 and k_above < n:
            sell_price = low + (k_above + 1) * step
        shares = r.get("shares")
        try:
            shares = float(shares) if shares is not None and not pd.isna(shares) else 0.0
        except Exception:
            shares = 0.0
        lot = int(max(min_lot, math.floor(shares / n / min_lot) * min_lot)) if shares > 0 else min_lot
        rows.append({
            "代码": r.get("code"),
            "名称": r.get("name"),
            "基准价": round(base, 3),
            "下沿": round(low, 3),
            "上沿": round(high, 3),
            "上沿%": round(up_pct, 2),
            "下沿%": round(down_pct, 2),
            "每格步长%": round(step / base * 100.0, 2),
            "当前档位": f"{pos}/{n}",
            "下一买入价": round(buy_price, 3),
            "下一卖出价": round(sell_price, 3),
            "每份份数": lot,
            "每份金额": round(lot * price, 0),
        })
    return pd.DataFrame(rows)
