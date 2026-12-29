"""网格交易参考模块（参数化：基准价 ±20%、10 份；基准价固化；支持单只 grid_up_pct / grid_down_pct 覆盖）。

- 全局默认在 rules_config.GRID（range_pct=20、levels=10、max_price=10、lock_base=True）；
- 基准价默认「固化」：首次启用时写入 config（grid_base_price:<code> / grid_base_date:<code>），
  之后不随行情刷新自动漂移（否则基准随价格移动，无法执行跌买涨卖）；需显式重置才更新；
- 单只标的可在配置表填写 grid_up_pct / grid_down_pct（>0 生效，否则继承全局）；
  例如创业板/科创等可设 8%，红利/中证500 可设 5%；
- 单价 > max_price（默认 10 元，一手 >1 万）的品种默认不参与网格；
  若手工填写了覆盖参数则保留（levels 降到 3），并标注「每格金额过大，仅参考」。
仅生成网格参考价位（下一买入/卖出价、当前档位），不自动生成买卖指令。
"""

from __future__ import annotations

import math
from datetime import datetime

import pandas as pd

from . import rules_config as RC
from . import storage as S


def _pct_or_none(v) -> float | None:
    try:
        if v is None or pd.isna(v):
            return None
        f = float(v)
        return f if f > 0 else None
    except Exception:
        return None


def _price(v) -> float | None:
    try:
        if v is None or pd.isna(v):
            return None
        f = float(v)
        return f if f > 0 else None
    except Exception:
        return None


def high_price_excluded(diag: pd.DataFrame) -> list[dict]:
    """返回因单价 > GRID.max_price 被默认排除、且未填单只覆盖参数的品种列表。"""
    limit = float(RC.GRID.get("max_price") or 0)
    out: list[dict] = []
    if diag is None or diag.empty or limit <= 0:
        return out
    for r in diag.to_dict("records"):
        price = _price(r.get("price"))
        if price is None or price <= limit:
            continue
        if _pct_or_none(r.get("grid_up_pct")) or _pct_or_none(r.get("grid_down_pct")):
            continue
        out.append({
            "code": r.get("code"), "name": r.get("name"),
            "price": round(price, 3), "lot_amount": round(price * 100, 0),
        })
    return out


def resolve_base_prices(diag: pd.DataFrame, reset: bool = False,
                        persist: bool = True) -> dict[str, dict]:
    """固化网格基准价：首次启用写入 config，之后不随行情刷新自动改动；reset=True 时按最新价重置。

    返回 {code: {"base": 基准价, "date": 设定日, "locked": 是否沿用历史基准}}。
    """
    out: dict[str, dict] = {}
    if diag is None or diag.empty:
        return out
    today = datetime.now().strftime("%Y-%m-%d")
    for r in diag.to_dict("records"):
        code = str(r.get("code") or "")
        price = _price(r.get("price"))
        if not code or price is None:
            continue
        key_p, key_d = f"grid_base_price:{code}", f"grid_base_date:{code}"
        base = None if reset else S.get_config(key_p)
        day = None if reset else S.get_config(key_d)
        base_v = None
        try:
            base_v = float(base) if base is not None else None
        except Exception:
            base_v = None
        if base_v is None or base_v <= 0:
            base_v = float(price)
            day = today
            locked = False
            if persist:
                S.set_config(key_p, round(base_v, 4))
                S.set_config(key_d, day)
        else:
            locked = True
        out[code] = {"base": base_v, "date": day or "", "locked": locked}
    return out


def build_grid(diag: pd.DataFrame, range_pct: float | None = None, levels: int | None = None,
               base_price: float | None = None, bases: dict[str, dict] | None = None,
               filled: dict[str, list] | None = None) -> pd.DataFrame:
    """为每只标的生成网格参考。

    参数（None 时取 rules_config.GRID）：
    - range_pct: 全局基准价上下浮动百分比（默认 ±20%）
    - levels: 网格份数（默认 10 份）
    - base_price: 全局基准价覆盖（默认 None → 各标的固化基准价，见 resolve_base_prices）
    - bases: 已固化的基准价字典（None 时内部按 config 读取/首次写入）
    - filled: 已成交档位 {code: [档位序号...]}，用于跳过不再重复提示的档位
    单只覆盖：diag 行的 grid_up_pct / grid_down_pct（>0 时优先于全局 range_pct）。
    单价 > GRID.max_price 且无单只覆盖的品种默认排除（见 high_price_excluded）。
    """
    cfg = RC.GRID
    rng = float(cfg["range_pct"] if range_pct is None else range_pct)
    n = int(cfg["levels"] if levels is None else levels)
    min_lot = int(cfg.get("min_lot") or 100)
    limit = float(cfg.get("max_price") or 0)
    base_cfg = cfg.get("base_price") if base_price is None else base_price
    if base_cfg is None and bases is None:
        bases = resolve_base_prices(diag)
    cols = [
        "代码", "名称", "基准价", "基准设定日", "锁定", "下沿", "上沿", "上沿%", "下沿%", "每格步长%", "当前档位",
        "下一买入价", "下一卖出价", "每份份数", "每份金额", "说明",
    ]
    rows: list[dict] = []
    if diag is None or diag.empty or n <= 0 or rng <= 0:
        return pd.DataFrame(columns=cols)
    for r in diag.to_dict("records"):
        price = _price(r.get("price"))
        if price is None:
            continue
        up_override = _pct_or_none(r.get("grid_up_pct"))
        down_override = _pct_or_none(r.get("grid_down_pct"))
        high = limit > 0 and price > limit
        if high and not (up_override or down_override):
            continue  # 高单价品种默认不参与网格（报告 §6 单独标注）
        eff_n = min(n, 3) if high else n
        note = "单价高，每格金额过大，仅参考" if high else ""
        up_pct = up_override or rng
        down_pct = down_override or rng
        base_info = (bases or {}).get(str(r.get("code") or ""), {})
        base = float(base_cfg) if base_cfg else float(base_info.get("base") or price)
        base_day = str(base_info.get("date") or "") if not base_cfg else ""
        locked = bool(base_info.get("locked")) if not base_cfg else False
        low = base * (1.0 - down_pct / 100.0)
        high_p = base * (1.0 + up_pct / 100.0)
        span = high_p - low
        step = span / eff_n if eff_n > 0 else 0.0
        # 当前档位：0=下沿，eff_n=上沿
        pos = int((price - low) // step) if step > 0 else 0
        pos = max(0, min(eff_n, pos))
        # 已成交档位跳过（不重复提示同一格）
        done = {int(x) for x in (filled or {}).get(str(r.get("code") or ""), []) if x is not None}
        # 下一买入价 / 下一卖出价：以当前价为中心，取下方/上方最近一条网格线
        k_below = max(0, int(math.floor((price - low) / step)) if step > 0 else 0)
        k_above = min(eff_n, int(math.ceil((price - low) / step)) if step > 0 else eff_n)
        while k_below in done and k_below > 0:
            k_below -= 1
        while k_above in done and k_above < eff_n:
            k_above += 1
        buy_price = low + k_below * step
        if abs(buy_price - price) < 1e-9 and k_below > 0:
            buy_price = low + (k_below - 1) * step
        sell_price = low + k_above * step
        if abs(sell_price - price) < 1e-9 and k_above < eff_n:
            sell_price = low + (k_above + 1) * step
        shares = r.get("shares")
        try:
            shares = float(shares) if shares is not None and not pd.isna(shares) else 0.0
        except Exception:
            shares = 0.0
        if high:
            lot = min_lot
        else:
            lot = int(max(min_lot, math.floor(shares / eff_n / min_lot) * min_lot)) if shares > 0 else min_lot
        rows.append({
            "代码": r.get("code"),
            "名称": r.get("name"),
            "基准价": round(base, 3),
            "基准设定日": base_day or "—",
            "锁定": "是" if locked else "否",
            "下沿": round(low, 3),
            "上沿": round(high_p, 3),
            "上沿%": round(up_pct, 2),
            "下沿%": round(down_pct, 2),
            "每格步长%": round(step / base * 100.0, 2),
            "当前档位": f"{pos}/{eff_n}",
            "下一买入价": round(buy_price, 3),
            "下一卖出价": round(sell_price, 3),
            "每份份数": lot,
            "每份金额": round(lot * price, 0),
            "说明": note,
        })
    return pd.DataFrame(rows)
