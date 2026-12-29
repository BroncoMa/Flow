"""规则引擎：状态标签（PRD 6.1）与行动清单（PRD 6.2）。

规则 P0 写死，后续可配置；每条建议都必须带可追溯的理由。
"""

from __future__ import annotations

import math

import pandas as pd

from . import config as C
from . import rules_config as RC


def _num(v):
    if v is None:
        return None
    try:
        if pd.isna(v):
            return None
    except Exception:
        pass
    try:
        return float(v)
    except Exception:
        return None


def classify(row: dict) -> tuple[str, list[str]]:
    """返回 (状态标签, 附加标签列表)。"""
    name = str(row.get("name") or "")
    pe_pct = _num(row.get("pe_pct"))
    div = _num(row.get("dividend_yield"))
    premium = _num(row.get("premium_rate"))

    if row.get("is_commodity"):
        status = "规则待定"
    elif row.get("is_bond"):
        status = "现金管理" if "短融" in name else "规则待定"
    elif row.get("is_dividend"):
        if div is None:
            status = "数据缺失"
        elif div >= C.DIV_YIELD_LOW:
            status = "低估"
        elif div >= C.DIV_YIELD_HIGH:
            status = "合理"
        else:
            status = "偏高"
    else:
        if pe_pct is None:
            status = "数据缺失"
        elif pe_pct < C.PE_PCT_LOW:
            status = "低估"
        elif pe_pct <= C.PE_PCT_HIGH:
            status = "合理"
        elif pe_pct <= C.PE_PCT_EXTREME:
            status = "偏高"
        else:
            status = "高估"

    tags: list[str] = []
    if premium is not None:
        tier = RC.premium_tier(premium)  # 分级：>=10% 放弃 / >=8% 观望 / >5% 高溢价警告 / >2% 溢价关注
        if tier and tier.get("level") and tier["level"] != RC.PREMIUM_NORMAL_LEVEL:
            tags.append(tier["level"])
    dup_corr = _num(row.get("dup_corr"))
    if dup_corr is not None and dup_corr > C.CORR_WARN:
        tags.append("重复配置")
    if row.get("stop_loss"):
        tags.append("止损→淘汰池")
    if str(row.get("pool_type") or "") == "satellite" and "卫星池" not in tags:
        tags.append("卫星池")
    return status, tags


_STATUS_RANK = {"低估": 0, "合理": 1, "偏高": 2, "高估": 3}


def liquidity_tip(avg_amount_20d: float | None) -> str | None:
    """流动性差 ETF 拆分多日提示（20日均成交额，单位亿元）。

    < low_amount_yi：流动性偏低，建议拆分多日交易；
    < split_amount_yi：建议分 2~3 日执行；其余/缺失不提示。
    """
    v = _num(avg_amount_20d)
    if v is None:
        return None
    if v < RC.LIQUIDITY_TIP["low_amount_yi"]:
        return f"该ETF日均成交额偏低（{v:.2f}亿），建议拆分多日交易"
    if v < RC.LIQUIDITY_TIP["split_amount_yi"]:
        return f"日均成交额 {v:.2f}亿，建议分2~3日执行"
    return None


def stop_verdict(pnl_pct, current_weight, pe_pct, above_ma20, rsi6,
                 loss_pct: float | None = None) -> tuple[int, int]:
    """止损双条件判定 -> (stop_loss, stop_soft)。

    触发 P0 清仓需同时满足：
      a) 浮亏 <= loss_pct 且 当前权重 < weight_max；
      b) 且（估值分位 > valuation_high_pct 或 趋势破位：跌破20日均线且 RSI6 < trend_rsi_below）。
    仅满足 a) 时返回 stop_soft=1（降级 P4 暂停补仓/观察），避免在估值合理时机械割肉。
    loss_pct 可覆盖 STOP_LOSS["loss_pct"]（用于回测参数扫描），None 时取配置默认值。
    """
    pnl = _num(pnl_pct)
    w = _num(current_weight)
    if pnl is None or w is None:
        return 0, 0
    loss_limit = float(RC.STOP_LOSS["loss_pct"] if loss_pct is None else loss_pct)
    if not (pnl <= loss_limit and w < RC.STOP_LOSS["weight_max"]):
        return 0, 0
    pe = _num(pe_pct)
    val_high = pe is not None and pe > RC.STOP_LOSS["valuation_high_pct"]
    rsi_v = _num(rsi6)
    trend_break = (
        above_ma20 is not None and not bool(above_ma20)
        and rsi_v is not None and rsi_v < RC.STOP_LOSS["trend_rsi_below"]
    )
    if val_high or trend_break:
        return 1, 0
    return 0, 1


def _batch_cap(plan: float, gate: dict) -> float:
    """QDII 单批金额上限：同时满足 batch_ratio 与 1/batches（避免份数取整后越界）。"""
    batches = max(int(gate.get("batches") or 1), 1)
    return max(min(float(plan) * float(gate.get("batch_ratio") or 1.0), float(plan) / batches), 0.0)


def qdii_buy_gate_verdict(row: dict) -> tuple[bool, str]:
    """跨境 ETF 分层买入门禁（溢价 + 净值MA20走平/上行 + RSI14 超卖回升，需同时满足）。

    仅当存在近1年溢价 20 分位值（premium_q20_1y）时启用严格框架；
    离线/回测诊断无分位数据时退回旧 QDII_BUY_GATE（兼容闸门）。
    严格框架下任一技术字段缺失一律禁止买入（缺失不推断）。
    """
    fw = RC.QDII_PREMIUM_FRAMEWORK
    tc = RC.TECH_CONFIRM
    prem = _num(row.get("premium_rate"))
    if prem is None:
        return False, "QDII 溢价率缺失，不推断"
    q20 = _num(row.get("premium_q20_1y"))
    if q20 is None:
        allow = float(RC.QDII_BUY_GATE["allow_max"])
        if prem > allow:
            return False, f"溢价率 {prem:.2f}% > {allow:.0f}%（兼容闸门）"
        return True, f"溢价率 {prem:.2f}% ≤ {allow:.0f}%（兼容闸门，无滚动分位）"
    cap = min(float(fw["buy_abs_cap"]), q20)
    if prem > cap:
        return False, (
            f"溢价率 {prem:.2f}% > 分层买入门槛 {cap:.2f}%"
            f"（min(绝对上限 {fw['buy_abs_cap']:.1f}%, 近1年{fw['buy_quantile']:.0f}分位 {q20:.2f}%)）"
        )
    nav, nma20 = _num(row.get("nav")), _num(row.get("nav_ma20"))
    slope, rebound = _num(row.get("nav_ma20_slope_pct")), row.get("rsi14_rebound")
    if nav is None or nma20 is None or slope is None or rebound is None:
        return False, "技术确认数据缺失（净值MA20/斜率/RSI14），不推断"
    if nav < nma20:
        return False, f"单位净值 {nav:.4f} 未站上净值MA20 {nma20:.4f}"
    if abs(slope) > float(tc["nav_ma_flat_pct"]):
        return False, (
            f"净值MA20 近{int(tc['nav_ma_lookback'])}日斜率 {slope:+.2f}% 未走平"
            f"（|Δ| > {float(tc['nav_ma_flat_pct']):.1f}%）"
        )
    if not bool(rebound):
        return False, (
            f"RSI{int(tc['rsi_period'])} 未出现 <{float(tc['rsi_oversold']):.0f} "
            f"后回升 >{float(tc['rsi_rebound']):.0f} 的反转确认"
        )
    return True, (
        f"分层买入确认：溢价率 {prem:.2f}% ≤ 门槛 {cap:.2f}%，净值站上MA20且走平"
        f"（斜率 {slope:+.2f}%），RSI{int(tc['rsi_period'])} 超卖回升确认"
    )


def qdii_exit_verdict(row: dict) -> tuple[str, str] | None:
    """跨境 ETF 溢价回归 / 技术位减仓判定，触发任一即执行（仅对有持仓的 QDII）。

    返回 (动作, 理由)；无明确触发返回 None。
    """
    if not row.get("is_qdii") or (_num(row.get("shares")) or 0.0) <= 0:
        return None
    fw = RC.QDII_PREMIUM_FRAMEWORK
    prem = _num(row.get("premium_rate"))
    rank = _num(row.get("premium_rank_1y"))
    price = _num(row.get("price"))
    ma50 = _num(row.get("ma50"))
    low60 = _num(row.get("low_60d"))
    if prem is not None and rank is not None:
        if rank >= float(fw["clear_quantile"]) and prem >= float(fw["clear_min"]):
            return (
                "建议清仓/换平价同类（高溢价回归）",
                f"溢价率 {prem:.2f}% 处于近1年 {rank:.1f}% 分位（≥{float(fw['clear_quantile']):.0f}% "
                f"且 ≥{float(fw['clear_min']):.0f}%）：高溢价回归风险显著，建议兑现并换入折价/平价同类",
            )
        if rank >= float(fw["trim_quantile"]) and prem >= float(fw["trim_min"]):
            return (
                "建议减半（高溢价回归）",
                f"溢价率 {prem:.2f}% 处于近1年 {rank:.1f}% 分位（≥{float(fw['trim_quantile']):.0f}% "
                f"且 ≥{float(fw['trim_min']):.0f}%）：趁高溢价减半，保留底仓等待回归",
            )
    if price is not None and ma50 is not None and prem is not None:
        band = float(fw["ma50_band_pct"]) / 100.0
        if abs(price - ma50) / ma50 <= band and prem > float(fw["ma50_resist_prem"]):
            return (
                "建议减半（MA50阻力+溢价虚高）",
                f"价格 {price:.3f} 反弹至50日均线 {ma50:.3f} 附近（±{float(fw['ma50_band_pct']):.0f}%）"
                f"且溢价率 {prem:.2f}% > {float(fw['ma50_resist_prem']):.0f}%：技术阻力叠加溢价虚高，建议减半",
            )
    if price is not None and low60 is not None and price < low60:
        return (
            "建议减仓（跌破近60日低点）",
            f"收盘价 {price:.3f} 跌破近{int(fw['low_window'])}日最低收盘价 {low60:.3f}："
            "中期下行空间打开，建议减仓控制回撤",
        )
    return None


def commodity_buy_gate_verdict(row: dict) -> tuple[bool, str]:
    """商品 ETF（金 ETF）买入门禁：溢价 + 净值MA20 + 金价企稳，三条件 AND，缺一不可。

    1) 溢价率 ≤ 0.5%（折价有利，基于最新可得净值，需标注滞后口径）；
    2) 净值站上 MA20 且 MA20 走平（|近5日斜率| ≤ 0.5%）；
    3) 金价企稳：AU0 连续 3 日收盘不创新低，且最近一日涨幅 >1% 阳线确认。
    任一数据缺失一律禁止买入（不推断）。
    """
    cf = RC.COMMODITY_FRAMEWORK
    prem = _num(row.get("premium_rate"))
    if prem is None:
        return False, "商品 ETF 溢价率缺失（缺净值或市价），不推断"
    if prem > float(cf["premium_buy_max"]):
        return False, f"溢价率 {prem:.2f}% > 买入上限 {float(cf['premium_buy_max']):.1f}%，避免承担溢价回归风险"
    nav, nma20 = _num(row.get("nav")), _num(row.get("nav_ma20"))
    slope = _num(row.get("nav_ma20_slope_pct"))
    if nav is None or nma20 is None or slope is None:
        return False, "技术确认数据缺失（净值MA20/斜率），不推断"
    if nav < nma20:
        return False, f"单位净值 {nav:.4f} 未站上净值MA20 {nma20:.4f}（中期趋势偏空，不宜左侧接刀）"
    flat = float(cf["nav_ma_flat_pct"])
    if abs(slope) > flat:
        return False, f"净值MA20 近5日斜率 {slope:+.2f}% 未走平（|Δ| > {flat:.1f}%）"
    stab = row.get("au_stabilized")
    if stab is None:
        return False, "金价企稳信号缺失（AU0 价格/成交量序列不足），不推断"
    if not bool(stab):
        no_low, bull = row.get("au_no_new_low_3d"), bool(row.get("au_bullish_confirm"))
        chg = _num(row.get("au_daily_chg_pct"))
        parts = []
        if no_low is not None and not bool(no_low):
            parts.append("近3日仍有收盘创新低")
        if not bull:
            parts.append(f"未见 >{float(cf['gold_stabilize_up_pct']):.0f}% 阳线确认"
                         + (f"（当日 {chg:+.2f}%）" if chg is not None else ""))
        return False, "金价未企稳：" + "、".join(parts or ["信号未确认"])
    chg = _num(row.get("au_daily_chg_pct"))
    chg_txt = f"且阳线确认（当日 {chg:+.2f}%）" if chg is not None else "且阳线确认"
    return True, (
        f"买入三条件确认：溢价 {prem:+.2f}% ≤ {float(cf['premium_buy_max']):.1f}%，"
        f"净值站上MA20且走平（斜率 {slope:+.2f}%），"
        f"金价连续{int(cf['gold_stabilize_days'])}日不创新低{chg_txt}"
    )


def commodity_exit_verdict(row: dict) -> tuple[str, str] | None:
    """商品 ETF 出场判定（触发任一即执行，仅对有持仓的适用标的）：

    1) 价格反弹至 MA50 ±band，且未能放量突破（ETF 量比 < 阈值）→ 建议减半；
    2) 收盘价跌破近 60 日低点 → 建议减仓；
    3) 金价单日大跌 >2% 且 AU0 成交量放大 → 建议减仓。
    """
    if str(row.get("code")) not in [str(c) for c in RC.COMMODITY_FRAMEWORK["codes"]]:
        return None
    if (_num(row.get("shares")) or 0.0) <= 0:
        return None
    cf = RC.COMMODITY_FRAMEWORK
    price, ma50 = _num(row.get("price")), _num(row.get("ma50"))
    low60 = _num(row.get("low_60d"))

    if price is not None and ma50 is not None and ma50 > 0:
        band = float(cf["ma50_band_pct"]) / 100.0
        if abs(price - ma50) / ma50 <= band:
            vr = _num(row.get("volume_ratio_20d"))
            vol_thr = float(cf["ma50_volume_ratio"])
            if vr is None:
                vol_txt = "量能数据缺失、无法确认放量突破"
            elif vr < vol_thr:
                vol_txt = f"量比 {vr:.2f} < {vol_thr:.1f}（未放量突破）"
            else:
                vol_txt = None
            if vol_txt:
                return (
                    "建议减半（反弹至MA50阻力）",
                    f"价格 {price:.3f} 反弹至50日均线 {ma50:.3f} 附近（±{float(cf['ma50_band_pct']):.0f}%），"
                    f"{vol_txt}：下跌趋势中的反弹视为下跌中继，建议减半锁定/控制回撤",
                )
    if price is not None and low60 is not None and price < low60:
        return (
            "建议减仓（跌破近60日低点）",
            f"收盘价 {price:.3f} 有效跌破近{int(cf['low_window'])}日最低收盘价 {low60:.3f}："
            "中期下行空间打开，建议减仓控制回撤",
        )
    if bool(row.get("au_big_drop_volume")):
        chg = _num(row.get("au_daily_chg_pct"))
        vr = _num(row.get("au_volume_ratio"))
        return (
            "建议减仓（金价放量下跌）",
            f"黄金 {cf['gold_source']} 单日跌幅 {chg:+.2f}%（≤{float(cf['gold_drop_pct']):.0f}%）"
            + (f"且量比 {vr:.2f} ≥ {float(cf['gold_volume_ratio']):.1f}" if vr is not None else "且放量")
            + "：可能是新一轮下跌启动，建议减仓控制风险",
        )
    return None


def flow_buy_gate_verdict(row: dict) -> tuple[bool, str]:
    """港股红利 ETF（513920）买入门禁：溢价 + 净值站稳MA20且平缓 + 资金流出放缓，AND，缺一不可。

    1) 溢价率 ≤ 0.5%（折价有利，基于最新可得净值/IOPV估算，需标注口径）；
    2) 净值站上 MA20 且 MA20 走平/平缓上行（|近5日斜率| ≤ 1.0%）；
    3) 资金流出放缓：单日净赎回收窄至 ≤1000万元，或最近 2 日连续净申购。
    份额数据缺失时禁止买入（不推断）。
    """
    cf = RC.ETF_FLOW_FRAMEWORK
    prem = _num(row.get("premium_rate"))
    if prem is None:
        return False, "溢价率缺失（缺净值或市价），不推断"
    if prem > float(cf["premium_buy_max"]):
        return False, f"溢价率 {prem:.2f}% > 买入上限 {float(cf['premium_buy_max']):.1f}%，避免承担溢价回归风险"
    nav, nma20 = _num(row.get("nav")), _num(row.get("nav_ma20"))
    slope = _num(row.get("nav_ma20_slope_pct"))
    if nav is None or nma20 is None or slope is None:
        return False, "技术确认数据缺失（净值MA20/斜率），不推断"
    if nav < nma20:
        return False, f"单位净值 {nav:.4f} 未站上净值MA20 {nma20:.4f}，短期趋势未企稳"
    flat = float(cf["nav_ma_flat_pct"])
    if abs(slope) > flat:
        return False, f"净值MA20 近5日斜率 {slope:+.2f}% 超出走平/平缓阈值（|Δ| ≤ {flat:.1f}%）"
    eased = row.get("flow_eased")
    if eased is None:
        return False, "份额资金流数据缺失（上交所日频份额序列不足），不推断"
    if not bool(eased):
        f1 = _num(row.get("flow_1d_wan"))
        f5 = _num(row.get("flow_5d_wan"))
        parts = []
        if f1 is not None:
            parts.append(f"单日净申赎 {f1:+,.0f} 万元")
        if f5 is not None:
            parts.append(f"近5日累计 {f5:+,.0f} 万元")
        return False, (
            "资金流出未放缓：" + "，".join(parts or ["净赎回未收窄"])
            + f"（需单日净赎回 ≤ {float(cf['flow_ease_wan']):.0f} 万元或连续2日净申购）"
        )
    f1 = _num(row.get("flow_1d_wan"))
    return True, (
        f"买入三条件确认：溢价 {prem:+.2f}% ≤ {float(cf['premium_buy_max']):.1f}%，"
        f"净值站稳MA20且平缓（斜率 {slope:+.2f}%），"
        "资金流出放缓（单日净赎回收窄至千万级以下或连续净申购"
        + (f"，当日 {f1:+,.0f} 万元" if f1 is not None else "") + "）"
    )


def flow_exit_verdict(row: dict) -> tuple[str, str] | None:
    """港股红利 ETF 出场判定（触发任一即执行，仅对有持仓的框架内标的）：

    1) 价格反弹至近 120 日高点 ±1.5% 且未放量（量比 < 1.2）→ 前高滞涨，建议减半；
    2) RSI(14) > 70 → 超买，建议减仓；
    3) 资金流出加速：单日净赎回 >5000万元，或近5日净流出较前5日扩大 → 建议减仓。
    """
    if str(row.get("code")) not in [str(c) for c in RC.ETF_FLOW_FRAMEWORK["codes"]]:
        return None
    if (_num(row.get("shares")) or 0.0) <= 0:
        return None
    cf = RC.ETF_FLOW_FRAMEWORK
    price, high = _num(row.get("price")), _num(row.get("high_120d"))
    if price is not None and high is not None and high > 0:
        band = float(cf["high_band_pct"]) / 100.0
        if abs(high - price) / high <= band:
            vr = _num(row.get("volume_ratio_20d"))
            vol_thr = float(cf["high_volume_ratio"])
            if vr is None:
                vol_txt = "量能数据缺失、无法确认放量突破"
            elif vr < vol_thr:
                vol_txt = f"量比 {vr:.2f} < {vol_thr:.1f}（未放量突破）"
            else:
                vol_txt = None
            if vol_txt:
                return (
                    "建议减半（前高附近滞涨）",
                    f"价格 {price:.3f} 接近近{int(cf['high_window'])}日最高收盘价 {high:.3f}"
                    f"（±{float(cf['high_band_pct']):.1f}%），{vol_txt}：反弹至前高受阻，建议减半锁定收益",
                )
    rsi14 = _num(row.get("rsi14"))
    if rsi14 is not None and rsi14 > float(cf["rsi_overbought"]):
        return (
            "建议减仓（RSI14超买）",
            f"RSI(14) {rsi14:.1f} > {float(cf['rsi_overbought']):.0f}：短期超买，建议减仓兑现部分收益",
        )
    if bool(row.get("flow_accel")):
        f1 = _num(row.get("flow_1d_wan"))
        f5 = _num(row.get("flow_5d_wan"))
        parts = []
        if f1 is not None:
            parts.append(f"单日净申赎 {f1:+,.0f} 万元")
        if f5 is not None:
            parts.append(f"近5日累计 {f5:+,.0f} 万元")
        return (
            "建议减仓（资金流出加速）",
            f"份额资金流出加速（{'，'.join(parts or ['净赎回扩大'])}，阈值单日 >{float(cf['flow_accel_wan']):.0f} 万元"
            "或近5日净流出较前5日扩大）：规模持续缩水风险，建议减仓控制回撤",
        )
    return None


def broad_buy_gate_verdict(row: dict) -> tuple[bool, str]:
    """宽基 ETF（中证500 510500）买入门禁，三条件 AND、缺一不可：

    1) 资金流出放缓或转正：单日净赎回收窄至 ≤1亿元，或连续 2 日净申购；
    2) 净值站稳 MA20 且不再创新低：净值 ≥ 净值MA20、MA20 斜率 ≥0、且高于近20日前低（不含最新一日）；
    3) 估值安全边际：PE 分位 < 40%。
    份额/PE 缺失一律禁止买入（不推断）。
    """
    cf = RC.BROAD_FLOW_FRAMEWORK
    # ① 资金流出放缓或转正
    eased = row.get("flow_eased")
    if eased is None:
        return False, "份额资金流数据缺失（上交所日频份额序列不足），不推断"
    f1 = _num(row.get("flow_1d_wan"))
    f5 = _num(row.get("flow_5d_wan"))
    if not bool(eased):
        parts = []
        if f1 is not None:
            parts.append(f"单日净申赎 {f1:+,.0f} 万元")
        if f5 is not None:
            parts.append(f"近5日累计 {f5:+,.0f} 万元")
        return False, (
            "资金流出未放缓：" + "，".join(parts or ["净赎回未收窄"])
            + f"（需单日净赎回 ≤ {float(cf['flow_ease_wan']):.0f} 万元或连续2日净申购）"
        )
    # ② 净值站稳 MA20 且不再创新低
    nav, nma20, slope, low_prev = (_num(row.get(k)) for k in
                                   ("nav", "nav_ma20", "nav_ma20_slope_pct", "nav_low_20d"))
    if nav is None or nma20 is None or slope is None:
        return False, "技术确认数据缺失（净值MA20/斜率），不推断"
    if nav < nma20:
        return False, f"单位净值 {nav:.4f} 未站稳净值MA20 {nma20:.4f}，短期趋势未企稳"
    if slope < float(cf["nav_ma_min_slope_pct"]):
        return False, (
            f"净值MA20 近5日斜率 {slope:+.2f}% < {float(cf['nav_ma_min_slope_pct']):.1f}%，"
            "均线仍在下行、中期趋势尚未修复"
        )
    if low_prev is None:
        return False, "近期低点数据缺失（净值序列不足），不推断"
    if nav <= low_prev:
        return False, (
            f"单位净值 {nav:.4f} 仍在下探（≤ 近{int(cf['low_window'])}日前低 {low_prev:.4f}），"
            "未确认「不再创新低」"
        )
    # ③ 估值安全边际
    pe_pct = _num(row.get("pe_pct"))
    if pe_pct is None:
        return False, "PE分位数据缺失，不推断"
    if pe_pct >= float(cf["pe_pct_max"]):
        return False, f"PE分位 {pe_pct:.1f}% ≥ {float(cf['pe_pct_max']):.0f}%，估值偏高、安全边际不足"
    flow_txt = (
        "买入三条件确认：资金流出放缓/转正（单日 "
        + (f"{f1:+,.0f} 万元" if f1 is not None else "—")
        + (f"，近5日 {f5:+,.0f} 万元" if f5 is not None else "")
        + "），"
        f"净值站稳MA20且不再创新低（{nav:.4f} ≥ MA20 {nma20:.4f}，"
        f"> 近{int(cf['low_window'])}日前低 {low_prev:.4f}，斜率 {slope:+.2f}%），"
        f"PE分位 {pe_pct:.1f}% < {float(cf['pe_pct_max']):.0f}%"
    )
    return True, flow_txt


def broad_exit_verdict(row: dict) -> tuple[str, str] | None:
    """宽基 ETF 出场判定（触发任一即减半，仅对有持仓的框架内标的）：

    1) 价格反弹至 MA50 ±1.5%（≈前期密集成交区/中期均线压力）且未放量（量比 <1.2）→ 减半；
    2) 资金流出加速：单日净赎回 >5亿元，或近5日净流出较前5日扩大 ≥5亿元 → 减半；
    3) 单位净值跌破近20日前低（近期回调低点失守）→ 减半。
    """
    if str(row.get("code")) not in [str(c) for c in RC.BROAD_FLOW_FRAMEWORK["codes"]]:
        return None
    if (_num(row.get("shares")) or 0.0) <= 0:
        return None
    cf = RC.BROAD_FLOW_FRAMEWORK
    price, ma50 = _num(row.get("price")), _num(row.get("ma50"))
    if price is not None and ma50 is not None and ma50 > 0:
        band = float(cf["resist_band_pct"]) / 100.0
        if abs(price - ma50) / ma50 <= band:
            vr = _num(row.get("volume_ratio_20d"))
            vol_thr = float(cf["resist_volume_ratio"])
            if vr is None:
                vol_txt = "量能数据缺失、无法确认放量突破"
            elif vr < vol_thr:
                vol_txt = f"量比 {vr:.2f} < {vol_thr:.1f}（未放量突破）"
            else:
                vol_txt = None
            if vol_txt:
                return (
                    "建议减半（反弹至密集成交区受阻）",
                    f"价格 {price:.3f} 处于 MA50 {ma50:.4f} ±{float(cf['resist_band_pct']):.1f}% 阻力区"
                    f"（≈前期密集成交区/中期均线压力），{vol_txt}：反弹受阻，建议减半锁定收益",
                )
    if bool(row.get("flow_accel")):
        f1 = _num(row.get("flow_1d_wan"))
        f5 = _num(row.get("flow_5d_wan"))
        parts = []
        if f1 is not None:
            parts.append(f"单日净申赎 {f1:+,.0f} 万元")
        if f5 is not None:
            parts.append(f"近5日累计 {f5:+,.0f} 万元")
        return (
            "建议减半（资金流出加速）",
            f"份额资金流出加速（{'，'.join(parts or ['净赎回扩大'])}，阈值单日 >{float(cf['flow_accel_wan']):.0f} 万元"
            "或近5日净流出较前5日扩大）：机构资金持续撤离，建议减半控制回撤",
        )
    nav, low_prev = _num(row.get("nav")), _num(row.get("nav_low_20d"))
    if nav is not None and low_prev is not None and nav < low_prev:
        return (
            "建议减半（跌破近期低点）",
            f"单位净值 {nav:.4f} 跌破近{int(cf['low_window'])}日前低 {low_prev:.4f}："
            "近期回调低点失守，中期下行空间打开，建议减半控制回撤",
        )
    return None


def bluechip_buy_gate_verdict(row: dict) -> tuple[bool, str]:
    """蓝筹宽基 ETF（沪深300 510300）买入门禁，三条件 AND + 估值高位否决：

    1) 资金净流入持续：近5日与近20日累计净流入均为正（资金托底）；
    2) 净值站上 MA20 且 MA20 走平/上行：nav ≥ nav_ma20 且 近5日斜率 ≥0；
    3) RSI14 从超卖区回升至 40 以上：近 lookback 曾 <40，当前 ≥40 且高于前值；
    优化：PE 分位 ≥70%（偏高）时一票否决，不追高（缺失时不启用否决、仅提示）。
    份额/净值均线/RSI 缺失一律禁止买入（不推断）。
    """
    cf = RC.BLUECHIP_FRAMEWORK
    # ① 资金净流入持续（近5日、近20日均净流入）
    f1, f5, f20 = (_num(row.get(k)) for k in ("flow_1d_wan", "flow_5d_wan", "flow_20d_wan"))
    if f5 is None or f20 is None:
        return False, "份额资金流数据缺失（上交所日频份额序列不足），不推断"
    min5, min20 = float(cf["flow_5d_min_wan"]), float(cf["flow_20d_min_wan"])
    if not (f5 > min5 and f20 > min20):
        return False, (
            f"资金净流入未持续：近5日 {f5 / 1e4:+.2f} 亿元、近20日 {f20 / 1e4:+.2f} 亿元"
            "（需两窗口均为净流入，资金托底未确认）"
        )
    # ② 净值站上 MA20 且走平/上行
    nav, nma20, slope = (_num(row.get(k)) for k in ("nav", "nav_ma20", "nav_ma20_slope_pct"))
    if nav is None or nma20 is None or slope is None:
        return False, "技术确认数据缺失（净值MA20/斜率），不推断"
    if nav < nma20:
        return False, f"单位净值 {nav:.4f} 未站上净值MA20 {nma20:.4f}，均线系统仍空头压制"
    if slope < float(cf["nav_ma_min_slope_pct"]):
        return False, (
            f"净值MA20 近5日斜率 {slope:+.2f}% < {float(cf['nav_ma_min_slope_pct']):.1f}%，"
            "均线仍在下行、未走平"
        )
    # ③ RSI14 从超卖区回升至 40 以上
    rsi, prev, rmin = (_num(row.get(k)) for k in ("rsi14", "rsi14_prev", "rsi14_recent_min"))
    if rsi is None or prev is None or rmin is None:
        return False, "RSI14 数据缺失（价格序列不足），不推断"
    if rsi < float(cf["rsi_rebound"]):
        return False, (
            f"RSI14 {rsi:.1f} < {float(cf['rsi_rebound']):.0f}：仍处超卖区、未回升至 40 以上，"
            "超卖可以更超卖，不宜左侧重仓"
        )
    if rsi <= prev:
        return False, f"RSI14 {rsi:.1f} 未回升（前值 {prev:.1f}），反转尚未确认"
    if rmin >= float(cf["rsi_oversold"]):
        return False, (
            f"近{int(cf['rsi_lookback'])}日 RSI14 最低 {rmin:.1f} 未进入超卖区"
            f"（<{float(cf['rsi_oversold']):.0f}），缺少超卖修复确认"
        )
    # 估值高位否决（优化，沿用核心策略估值纪律）
    pe_pct = _num(row.get("pe_pct"))
    if pe_pct is not None and pe_pct >= float(cf["pe_pct_veto"]):
        return False, (
            f"PE分位 {pe_pct:.1f}% ≥ {float(cf['pe_pct_veto']):.0f}%（估值偏高），"
            "核心策略估值纪律一票否决、不追高"
        )
    pe_txt = (
        f"PE分位 {pe_pct:.1f}% < {float(cf['pe_pct_veto']):.0f}%（估值高位否决未触发）"
        if pe_pct is not None else "PE分位数据缺失（估值高位否决未启用）"
    )
    return True, (
        "买入三条件确认：资金净流入持续（近5日 "
        + (f"{f5 / 1e4:+.2f} 亿元" if f5 is not None else "—")
        + f"，近20日 {f20 / 1e4:+.2f} 亿元"
        + (f"，单日 {f1 / 1e4:+.2f} 亿元" if f1 is not None else "") + "），"
        f"净值站上MA20且走平（{nav:.4f} ≥ MA20 {nma20:.4f}，斜率 {slope:+.2f}%），"
        f"RSI14 {rsi:.1f} ≥ {float(cf['rsi_rebound']):.0f} 且自超卖区回升"
        f"（前值 {prev:.1f}，近{int(cf['rsi_lookback'])}日最低 {rmin:.1f}），{pe_txt}"
    )


def bluechip_exit_verdict(row: dict) -> tuple[str, str] | None:
    """蓝筹宽基 ETF（510300）出场判定（触发任一即减半，仅对有持仓的框架内标的）：

    1) 价格反弹至 MA50 ±1.5%（≈前期密集成交区/中期均线压力）且未放量（量比 <1.2）→ 减半；
    2) 资金净流入趋势逆转：连续 ≥3 日净赎回，或单日净赎回 >20 亿元 → 减半；
    3) RSI14 冲高至 60~70 后拐头向下（跌破 60 且低于前值）→ 减半。
    """
    if str(row.get("code")) not in [str(c) for c in RC.BLUECHIP_FRAMEWORK["codes"]]:
        return None
    if (_num(row.get("shares")) or 0.0) <= 0:
        return None
    cf = RC.BLUECHIP_FRAMEWORK
    price, ma50 = _num(row.get("price")), _num(row.get("ma50"))
    if price is not None and ma50 is not None and ma50 > 0:
        band = float(cf["resist_band_pct"]) / 100.0
        if abs(price - ma50) / ma50 <= band:
            vr = _num(row.get("volume_ratio_20d"))
            vol_thr = float(cf["resist_volume_ratio"])
            if vr is None:
                vol_txt = "量能数据缺失、无法确认放量突破"
            elif vr < vol_thr:
                vol_txt = f"量比 {vr:.2f} < {vol_thr:.1f}（未放量突破）"
            else:
                vol_txt = None
            if vol_txt:
                return (
                    "建议减半（反弹至MA50阻力）",
                    f"价格 {price:.3f} 处于 MA50 {ma50:.4f} ±{float(cf['resist_band_pct']):.1f}% 阻力区"
                    f"（≈前期密集成交区/中期均线压力），{vol_txt}：反弹受阻，建议减半锁定收益",
                )
    streak = _num(row.get("flow_outflow_streak"))
    f1 = _num(row.get("flow_1d_wan"))
    days_thr = int(cf["flow_redeem_days"])
    if streak is not None and streak >= days_thr:
        return (
            "建议减半（资金净流入趋势逆转）",
            f"份额连续 {int(streak)} 个交易日净赎回（≥{days_thr} 日）：托底资金撤退迹象，"
            "建议减半控制回撤",
        )
    thr = float(cf["flow_redeem_1d_wan"])
    if f1 is not None and f1 <= -thr:
        return (
            "建议减半（资金净流入趋势逆转）",
            f"单日份额净赎回 {abs(f1) / 1e4:.2f} 亿元 ≥ {thr / 1e4:.0f} 亿元："
            "托底资金单日大幅撤退，建议减半控制回撤",
        )
    if bool(row.get("rsi14_fade")):
        rsi, prev = _num(row.get("rsi14")), _num(row.get("rsi14_prev"))
        return (
            "建议减半（RSI冲高后拐头向下）",
            f"RSI14 曾回升至 {float(cf['rsi_fade_zone_low']):.0f}~{float(cf['rsi_fade_zone_high']):.0f} 区间，"
            + (f"现回落至 {rsi:.1f}（前值 {prev:.1f}，跌破 {float(cf['rsi_fade_below']):.0f}）"
               if rsi is not None and prev is not None else "现跌破 60 拐头向下")
            + "：超跌修复完成后的二次探底信号，建议减半",
        )
    return None


def growth_buy_gate_verdict(row: dict) -> tuple[bool, str]:
    """成长宽基 ETF（创业板 159915）买入门禁，三条件 AND + 估值高位否决：

    1) 资金净流入持续：近5日与近20日累计净流入均为正（越跌越买、资金托底）；
    2) RSI14 从超卖区回升至 40 以上：近 lookback 曾 <40，当前 ≥40 且高于前值；
    3) 净值站上 MA20 且 MA20 走平/上行：nav ≥ nav_ma20 且 近5日斜率 ≥0；
    优化：PE 分位 ≥70%（偏高）时一票否决，不追高（缺失时不启用否决、仅提示）。
    份额/净值均线/RSI 缺失一律禁止买入（不推断）。
    """
    cf = RC.GROWTH_FRAMEWORK
    # ① 资金净流入持续（近5日、近20日均净流入）
    f1, f5, f20 = (_num(row.get(k)) for k in ("flow_1d_wan", "flow_5d_wan", "flow_20d_wan"))
    if f5 is None or f20 is None:
        return False, "份额资金流数据缺失（深交所日频份额序列不足），不推断"
    min5, min20 = float(cf["flow_5d_min_wan"]), float(cf["flow_20d_min_wan"])
    if not (f5 > min5 and f20 > min20):
        return False, (
            f"资金净流入未持续：近5日 {f5 / 1e4:+.2f} 亿元、近20日 {f20 / 1e4:+.2f} 亿元"
            "（需两窗口均为净流入，资金托底未确认）"
        )
    # ② RSI14 从超卖区回升至 40 以上
    rsi, prev, rmin = (_num(row.get(k)) for k in ("rsi14", "rsi14_prev", "rsi14_recent_min"))
    if rsi is None or prev is None or rmin is None:
        return False, "RSI14 数据缺失（价格序列不足），不推断"
    if rsi < float(cf["rsi_rebound"]):
        return False, (
            f"RSI14 {rsi:.1f} < {float(cf['rsi_rebound']):.0f}：仍处超卖区、未回升至 40 以上，"
            "超卖可以更超卖，不宜左侧重仓"
        )
    if rsi <= prev:
        return False, f"RSI14 {rsi:.1f} 未回升（前值 {prev:.1f}），反转尚未确认"
    if rmin >= float(cf["rsi_oversold"]):
        return False, (
            f"近{int(cf['rsi_lookback'])}日 RSI14 最低 {rmin:.1f} 未进入超卖区"
            f"（<{float(cf['rsi_oversold']):.0f}），缺少超卖修复确认"
        )
    # ③ 净值站上 MA20 且走平/上行
    nav, nma20, slope = (_num(row.get(k)) for k in ("nav", "nav_ma20", "nav_ma20_slope_pct"))
    if nav is None or nma20 is None or slope is None:
        return False, "技术确认数据缺失（净值MA20/斜率），不推断"
    if nav < nma20:
        return False, f"单位净值 {nav:.4f} 未站上净值MA20 {nma20:.4f}，均线系统仍空头压制"
    if slope < float(cf["nav_ma_min_slope_pct"]):
        return False, (
            f"净值MA20 近5日斜率 {slope:+.2f}% < {float(cf['nav_ma_min_slope_pct']):.1f}%，"
            "均线仍在下行、未走平"
        )
    # 估值高位否决（优化，沿用核心策略估值纪律）
    pe_pct = _num(row.get("pe_pct"))
    if pe_pct is not None and pe_pct >= float(cf["pe_pct_veto"]):
        return False, (
            f"PE分位 {pe_pct:.1f}% ≥ {float(cf['pe_pct_veto']):.0f}%（估值偏高），"
            "核心策略估值纪律一票否决、不追高"
        )
    pe_txt = (
        f"PE分位 {pe_pct:.1f}% < {float(cf['pe_pct_veto']):.0f}%（估值高位否决未触发）"
        if pe_pct is not None else "PE分位数据缺失（估值高位否决未启用）"
    )
    return True, (
        "买入三条件确认：资金净流入持续（近5日 "
        + (f"{f5 / 1e4:+.2f} 亿元" if f5 is not None else "—")
        + f"，近20日 {f20 / 1e4:+.2f} 亿元"
        + (f"，单日 {f1 / 1e4:+.2f} 亿元" if f1 is not None else "") + "），"
        f"RSI14 {rsi:.1f} ≥ {float(cf['rsi_rebound']):.0f} 且自超卖区回升"
        f"（前值 {prev:.1f}，近{int(cf['rsi_lookback'])}日最低 {rmin:.1f}），"
        f"净值站上MA20且走平（{nav:.4f} ≥ MA20 {nma20:.4f}，斜率 {slope:+.2f}%），{pe_txt}"
    )


def growth_exit_verdict(row: dict) -> tuple[str, str] | None:
    """成长宽基 ETF（159915）出场判定（触发任一即减半，仅对有持仓的框架内标的）：

    1) 价格反弹至净值MA20 ±1.5%（短期直接阻力）且未放量（量比 <1.2）→ 减半；
    2) RSI14 回升至 50~60 后拐头向下（跌破 50 且低于前值）→ 减半；
    3) 资金净流入趋势逆转：连续 ≥3 日净赎回，或单日净赎回 >20 亿元 → 减半。
    """
    if str(row.get("code")) not in [str(c) for c in RC.GROWTH_FRAMEWORK["codes"]]:
        return None
    if (_num(row.get("shares")) or 0.0) <= 0:
        return None
    cf = RC.GROWTH_FRAMEWORK
    price, nma20 = _num(row.get("price")), _num(row.get("nav_ma20"))
    if price is not None and nma20 is not None and nma20 > 0:
        band = float(cf["resist_band_pct"]) / 100.0
        if abs(price - nma20) / nma20 <= band:
            vr = _num(row.get("volume_ratio_20d"))
            vol_thr = float(cf["resist_volume_ratio"])
            if vr is None:
                vol_txt = "量能数据缺失、无法确认放量突破"
            elif vr < vol_thr:
                vol_txt = f"量比 {vr:.2f} < {vol_thr:.1f}（未放量突破）"
            else:
                vol_txt = None
            if vol_txt:
                return (
                    "建议减半（反弹至MA20阻力）",
                    f"价格 {price:.3f} 处于净值MA20 {nma20:.4f} ±{float(cf['resist_band_pct']):.1f}% 阻力区"
                    f"（短期直接阻力），{vol_txt}：反弹受阻，建议减半锁定收益",
                )
    if bool(row.get("rsi14_fade")):
        rsi, prev = _num(row.get("rsi14")), _num(row.get("rsi14_prev"))
        return (
            "建议减半（RSI冲高后拐头向下）",
            f"RSI14 曾回升至 {float(cf['rsi_fade_zone_low']):.0f}~{float(cf['rsi_fade_zone_high']):.0f} 区间，"
            + (f"现回落至 {rsi:.1f}（前值 {prev:.1f}，跌破 {float(cf['rsi_fade_below']):.0f}）"
               if rsi is not None and prev is not None else "现跌破 50 拐头向下")
            + "：超卖修复完成后的二次探底信号，建议减半",
        )
    streak = _num(row.get("flow_outflow_streak"))
    f1 = _num(row.get("flow_1d_wan"))
    days_thr = int(cf["flow_redeem_days"])
    if streak is not None and streak >= days_thr:
        return (
            "建议减半（资金净流入趋势逆转）",
            f"份额连续 {int(streak)} 个交易日净赎回（≥{days_thr} 日）：托底资金撤退迹象，"
            "建议减半控制回撤",
        )
    thr = float(cf["flow_redeem_1d_wan"])
    if f1 is not None and f1 <= -thr:
        return (
            "建议减半（资金净流入趋势逆转）",
            f"单日份额净赎回 {abs(f1) / 1e4:.2f} 亿元 ≥ {thr / 1e4:.0f} 亿元："
            "托底资金单日大幅撤退，建议减半控制回撤",
        )
    return None


def hangseng_buy_gate_verdict(row: dict) -> tuple[bool, str]:
    """港股宽基 ETF（恒生 159920）买入门禁，三条件 AND：

    1) 资金流出明确收窄或转正：单日主力净流出 ≤500 万元（含净流入），或连续 ≥2 日主力净流入；
    2) 净值站上 MA20 且 MA20 走平/上行：nav ≥ nav_ma20 且 近5日斜率 ≥0；
    3) 折价率 ≤0%（折价或平价，买入无溢价损耗）。
    主力资金流（东财订单流口径）/净值均线/折溢价缺失一律禁止买入（不推断）。
    """
    cf = RC.HANGSENG_FRAMEWORK
    f1, streak = _num(row.get("main_flow_1d_wan")), _num(row.get("main_flow_inflow_streak"))
    if f1 is None:
        return False, "主力资金流数据缺失（东财资金流序列不足），不推断"
    tiny = float(cf["flow_tiny_outflow_wan"])
    streak_min = int(cf["flow_inflow_streak_min"])
    if not (f1 >= -tiny or (streak is not None and int(streak) >= streak_min)):
        return False, (
            f"资金流出未收窄/转正：单日主力净流出 {abs(f1):,.0f} 万元"
            f"（需收窄至 ≤{tiny:,.0f} 万元，或连续 ≥{streak_min} 日净流入；"
            f"当前连续净流入 {int(streak or 0)} 日），无增量资金、反弹难持续"
        )
    # ② 净值站上 MA20 且走平/上行
    nav, nma20, slope = (_num(row.get(k)) for k in ("nav", "nav_ma20", "nav_ma20_slope_pct"))
    if nav is None or nma20 is None or slope is None:
        return False, "技术确认数据缺失（净值MA20/斜率），不推断"
    if nav < nma20:
        return False, f"单位净值 {nav:.4f} 未站上净值MA20 {nma20:.4f}，底部震荡尚未确认企稳"
    if slope < float(cf["nav_ma_min_slope_pct"]):
        return False, (
            f"净值MA20 近5日斜率 {slope:+.2f}% < {float(cf['nav_ma_min_slope_pct']):.1f}%，"
            "均线仍在下行、未走平"
        )
    # ③ 折价率 ≤0%（折价或平价）
    prem = _num(row.get("premium_rate"))
    if prem is None:
        return False, "折溢价数据缺失（缺净值/IOPV），不推断"
    if prem > float(cf["premium_buy_max"]):
        return False, (
            f"溢价率 {prem:+.2f}% > {float(cf['premium_buy_max']):+.1f}%：买入存在溢价损耗，"
            "需等折价/平价（≤0%）再考虑"
        )
    return True, (
        "买入三条件确认：资金流出收窄/转正（单日主力净流入 "
        + f"{f1:+,.0f} 万元"
        + (f"，连续净流入 {int(streak)} 日" if streak is not None and int(streak) > 0 else "")
        + f"；阈值 ≤{tiny:,.0f} 万元净流出 或 连续≥{streak_min}日净流入），"
        f"净值站上MA20且走平（{nav:.4f} ≥ MA20 {nma20:.4f}，斜率 {slope:+.2f}%），"
        f"折溢价 {prem:+.2f}% ≤ 0%（折价保护）"
    )


def hangseng_exit_verdict(row: dict) -> tuple[str, str] | None:
    """港股宽基 ETF（159920）出场判定（触发任一即减半，仅对有持仓的框架内标的）：

    1) 反弹至前期阻力区（1.35~1.36）放量滞涨（量比 ≥1.2 且当日涨幅 ≤0.5%）→ 减半；
    2) 资金流出加速：单日主力净流出 >3000 万元，或近5日净流出较前5日重新扩大 → 减半；
    3) 收盘跌破近20日回调低点 → 减半。
    """
    if str(row.get("code")) not in [str(c) for c in RC.HANGSENG_FRAMEWORK["codes"]]:
        return None
    if (_num(row.get("shares")) or 0.0) <= 0:
        return None
    cf = RC.HANGSENG_FRAMEWORK
    price = _num(row.get("price"))
    vr = _num(row.get("volume_ratio_20d"))
    chg = _num(row.get("daily_chg_pct"))
    lo, hi = float(cf["resist_low"]), float(cf["resist_high"])
    if (price is not None and lo <= price <= hi and vr is not None
            and vr >= float(cf["resist_volume_ratio"])
            and chg is not None and chg <= float(cf["resist_stall_chg_pct"])):
        return (
            "建议减半（阻力区放量滞涨）",
            f"价格 {price:.3f} 进入前期阻力区 {lo:.2f}~{hi:.2f}，量比 {vr:.2f} ≥"
            f"{float(cf['resist_volume_ratio']):.1f} 但当日涨幅仅 {chg:+.2f}%"
            f"（≤{float(cf['resist_stall_chg_pct']):.1f}%）：放量滞涨，建议减半锁定收益",
        )
    f1, f5, f5p = (_num(row.get(k)) for k in ("main_flow_1d_wan", "main_flow_5d_wan", "main_flow_prev5_wan"))
    thr = float(cf["flow_accel_1d_wan"])
    if f1 is not None and f1 <= -thr:
        return (
            "建议减半（资金流出加速）",
            f"单日主力净流出 {abs(f1):,.0f} 万元 ≥ {thr:,.0f} 万元：资金加速撤离，建议减半控制回撤",
        )
    if f5 is not None and f5p is not None and f5 < 0 and f5 < f5p:
        return (
            "建议减半（资金流出加速）",
            f"近5日主力净流出 {abs(f5):,.0f} 万元，较前5日（{f5p:+,.0f} 万元）重新扩大："
            "资金流出趋势恶化，建议减半控制回撤",
        )
    low = _num(row.get("prior_low_20d"))
    if price is not None and low is not None and price < low:
        return (
            "建议减半（跌破近期低点）",
            f"收盘价 {price:.3f} 跌破近{int(cf['low_window'])}日回调低点 {low:.3f}："
            "底部震荡格局可能被打破，建议减半",
        )
    return None


def sector_buy_gate_verdict(row: dict) -> tuple[bool, str]:
    """行业主题 ETF（人工智能 515070）买入门禁，三条件 AND、缺一不可：

    1) RSI14 从超卖区回升至 40 以上：近 lookback 曾 <40、当前 ≥40 且高于前值；
    2) 净值站上 MA20 且走平/上行：nav ≥ nav_ma20 且 MA20 近5日斜率 ≥0；
    3) 资金净流入持续扩大：连续净申购 ≥3 日、近5日净流入 ≥3000 万元且大于前5日。
    数据缺失一律禁止买入（不推断）。
    """
    cf = RC.SECTOR_FRAMEWORK
    # ① RSI14 从超卖区回升至 40 以上
    rsi, prev = _num(row.get("rsi14")), _num(row.get("rsi14_prev"))
    rmin = _num(row.get("rsi14_recent_min"))
    if rsi is None or prev is None:
        return False, "RSI14 数据缺失（价格序列不足），不推断"
    if rsi < float(cf["rsi_rebound"]):
        return False, (
            f"RSI14 {rsi:.1f} < {float(cf['rsi_rebound']):.0f}：仍处超卖区、未回升至 40 以上，"
            "超卖可以更超卖，不宜左侧重仓"
        )
    if rsi <= prev:
        return False, f"RSI14 {rsi:.1f} 未回升（前值 {prev:.1f}），反转尚未确认"
    if rmin is None or rmin >= float(cf["rsi_oversold"]):
        rmin_txt = "数据缺失" if rmin is None else f"最低 {rmin:.1f}"
        return False, (
            f"近{int(cf['rsi_lookback'])}日 RSI14 {rmin_txt} 未进入超卖区"
            f"（<{float(cf['rsi_oversold']):.0f}），缺少超卖修复确认"
        )
    # ② 净值站上 MA20 且走平/上行
    nav, nma20, slope = (_num(row.get(k)) for k in ("nav", "nav_ma20", "nav_ma20_slope_pct"))
    if nav is None or nma20 is None or slope is None:
        return False, "技术确认数据缺失（净值MA20/斜率），不推断"
    if nav < nma20:
        return False, f"单位净值 {nav:.4f} 未站上净值MA20 {nma20:.4f}，均线系统仍空头压制"
    if slope < float(cf["nav_ma_min_slope_pct"]):
        return False, (
            f"净值MA20 近5日斜率 {slope:+.2f}% < {float(cf['nav_ma_min_slope_pct']):.1f}%，"
            "均线仍在下行、未走平"
        )
    # ③ 资金净流入持续扩大
    streak = _num(row.get("flow_inflow_streak"))
    f5, f5p = _num(row.get("flow_5d_wan")), _num(row.get("flow_prev5_wan"))
    if streak is None or f5 is None:
        return False, "份额资金流数据缺失（上交所日频份额序列不足），不推断"
    if streak < int(cf["flow_inflow_streak_min"]):
        return False, (
            f"连续净申购仅 {int(streak)} 日 < {int(cf['flow_inflow_streak_min'])} 日，"
            "资金净流入尚未形成持续趋势"
        )
    if f5 < float(cf["flow_5d_min_wan"]):
        return False, (
            f"近5日累计净流入 {f5:+,.0f} 万元 < {float(cf['flow_5d_min_wan']):.0f} 万元，"
            "抄底资金力度不足"
        )
    if bool(cf["flow_5d_widen"]) and f5p is not None and f5 <= f5p:
        return False, (
            f"近5日净流入 {f5:+,.0f} 万元 未较前5日 {f5p:+,.0f} 万元扩大，"
            "资金净流入未持续放大"
        )
    return True, (
        f"买入三条件确认：RSI14 {rsi:.1f} ≥ {float(cf['rsi_rebound']):.0f} 且自超卖区回升"
        f"（前值 {prev:.1f}，近{int(cf['rsi_lookback'])}日最低 {rmin:.1f}），"
        f"净值站稳MA20且走平（{nav:.4f} ≥ MA20 {nma20:.4f}，斜率 {slope:+.2f}%），"
        f"资金净流入持续扩大（连续净申购 {int(streak)} 日，近5日 {f5:+,.0f} 万元"
        + (f" > 前5日 {f5p:+,.0f} 万元" if f5p is not None else "")
        + "）"
    )


def sector_exit_verdict(row: dict) -> tuple[str, str] | None:
    """行业主题 ETF 出场判定（触发任一即减半，仅对有持仓的框架内标的）：

    1) 价格反弹至净值MA20 ±1.5%（短期直接阻力）且放量滞涨（量比 ≥1.2、当日涨幅 <1%）；
    2) RSI14 回升至 50~60 区间后再度拐头向下（超卖修复完成后的二次探底信号）；
    3) 单日净流出 ≥1亿元（抄底资金不足以对冲抛压）。
    """
    if str(row.get("code")) not in [str(c) for c in RC.SECTOR_FRAMEWORK["codes"]]:
        return None
    if (_num(row.get("shares")) or 0.0) <= 0:
        return None
    cf = RC.SECTOR_FRAMEWORK
    price, nma20 = _num(row.get("price")), _num(row.get("nav_ma20"))
    vr, chg = _num(row.get("volume_ratio_20d")), _num(row.get("daily_chg_pct"))
    if price is not None and nma20 is not None and nma20 > 0:
        band = float(cf["ma20_band_pct"]) / 100.0
        if (abs(price - nma20) / nma20 <= band
                and vr is not None and vr >= float(cf["ma20_volume_ratio"])
                and chg is not None and chg < float(cf["stall_chg_pct"])):
            return (
                "建议减半（反弹至MA20附近放量滞涨）",
                f"价格 {price:.3f} 处于净值MA20 {nma20:.4f} ±{float(cf['ma20_band_pct']):.1f}% 短期阻力区，"
                f"量比 {vr:.2f} ≥ {float(cf['ma20_volume_ratio']):.1f} 但当日涨幅仅 {chg:+.2f}% "
                f"< {float(cf['stall_chg_pct']):.1f}%：放量滞涨，反弹受阻，建议减半",
            )
    if bool(row.get("rsi14_fade")):
        rsi, prev = _num(row.get("rsi14")), _num(row.get("rsi14_prev"))
        return (
            "建议减半（RSI修复后拐头向下）",
            f"RSI14 曾回升至 {float(cf['rsi_fade_zone_low']):.0f}~{float(cf['rsi_fade_zone_high']):.0f} 区间，"
            + (f"现回落至 {rsi:.1f}（前值 {prev:.1f}）"
               if rsi is not None and prev is not None else "现已跌破 50 拐头向下")
            + "：超卖修复完成后的二次探底信号，中期趋势仍弱，建议减半",
        )
    f1 = _num(row.get("flow_1d_wan"))
    thr = float(cf["flow_outflow_wan"])
    if f1 is not None and f1 <= -thr:
        return (
            "建议减半（单日净流出放大）",
            f"单日份额净流出 {abs(f1):,.0f} 万元 ≥ {thr / 1e4:.0f} 亿元："
            "抄底资金不足以对冲抛压，资金分歧加大，建议减半控制回撤",
        )
    return None


def cash_buy_gate_verdict(row: dict) -> tuple[bool, str]:
    """类现金 ETF（511360）买入/补仓门禁：溢价 ≤0.02% 且 carry 不显著劣于回购基准。

    - 折价 ≤ -0.05%：一级赎回/折价套利窗口，二级买入成本更低（放行并提示优先一级套利）；
    - 溢价 > +0.02%：买入即承担溢价回归损耗，不买；
    - 短窗口年化低于回购基准超过 carry_hurdle_bp（默认 30bp）：闲置资金优先逆回购/货基。
    数据缺失不推断（禁止买入）。
    """
    cf = RC.CASH_FRAMEWORK
    prem = _num(row.get("premium_rate"))
    if prem is None:
        return False, "折溢价数据缺失（缺净值或市价），不推断"
    if prem > float(cf["premium_buy_max"]):
        return False, f"溢价 {prem:+.2f}% > 买入上限 {float(cf['premium_buy_max']):.2f}%，买入即承担溢价回归损耗"
    spread = _num(row.get("cash_repo_spread_bp"))
    hurdle = float(cf["carry_hurdle_bp"])
    if spread is not None and spread < hurdle:
        y = _num(row.get("cash_yield_short_ann"))
        rr = _num(row.get("cash_repo_rate"))
        return False, (
            f"carry 劣于回购基准：20日年化 {y:.2f}% vs {cf['repo_symbol']} {rr:.2f}%（{spread:+.0f}bp < {hurdle:.0f}bp），"
            "闲置资金优先逆回购/货基"
        )
    y = _num(row.get("cash_yield_short_ann"))
    rr = _num(row.get("cash_repo_rate"))
    carry_txt = (
        f"，20日年化 {y:.2f}% vs {cf['repo_symbol']} {rr:.2f}%"
        + (f"（{spread:+.0f}bp）" if spread is not None else "")
        if y is not None and rr is not None else ""
    )
    if prem <= float(cf["discount_arb_min"]):
        return True, (
            f"折价 {prem:+.2f}% ≤ {float(cf['discount_arb_min']):+.2f}%：折价套利/一级赎回窗口，"
            f"二级买入成本更低{carry_txt}"
        )
    return True, f"溢价 {prem:+.2f}% ≤ {float(cf['premium_buy_max']):.2f}%，无溢价损耗{carry_txt}"


def cash_exit_verdict(row: dict) -> tuple[str, str] | None:
    """类现金 ETF（511360）出场预警（触发任一即执行）：

    1) 信用/流动性冲击：近250日最差单日净值跌幅 ≤ -0.20% → 减仓/核查底仓信用事件；
    2) 溢价 ≥ +0.05%（打新资金回流等短期高开）→ 卖出/切换现金工具窗口。
    折价扩大（≤ -0.05%）不视为卖出信号：建议等待收敛或一级赎回，避免二级恐慌杀跌。
    """
    if str(row.get("code")) not in [str(c) for c in RC.CASH_FRAMEWORK["codes"]]:
        return None
    if (_num(row.get("shares")) or 0.0) <= 0:
        return None
    cf = RC.CASH_FRAMEWORK
    if bool(row.get("cash_credit_shock")):
        wd = _num(row.get("cash_worst_day_pct"))
        wdate = row.get("cash_worst_day_date") or "近250日"
        return (
            "建议减仓（信用/流动性冲击预警）",
            f"近250日最差单日净值变动 {wd:+.2f}%（{wdate}）≤ {float(cf['credit_shock_daily_pct']):+.2f}%："
            "短融底仓可能遭遇信用/流动性冲击，建议减仓并核查持仓债券信用事件",
        )
    prem = _num(row.get("premium_rate"))
    if prem is not None and prem >= float(cf["premium_trim"]):
        return (
            "建议卖出/切换（溢价窗口）",
            f"溢价 {prem:+.2f}% ≥ {float(cf['premium_trim']):+.2f}%：现金替代品溢价偏高"
            "（新股申购结束资金回流等），是卖出/切换逆回购或货基的窗口",
        )
    return None


def cash_status_note(row: dict) -> str:
    """类现金 ETF 的持有/观察说明：折溢价区间、carry 对比回购、折价处置与未接入项。"""
    cf = RC.CASH_FRAMEWORK
    parts: list[str] = []
    prem = _num(row.get("premium_rate"))
    if prem is not None:
        if prem <= float(cf["discount_arb_min"]):
            parts.append(f"折价 {prem:+.3f}% ≤ {float(cf['discount_arb_min']):+.2f}%：避免二级恐慌卖出，等待收敛或一级赎回")
        elif prem >= float(cf["premium_trim"]):
            parts.append(f"溢价 {prem:+.3f}% ≥ {float(cf['premium_trim']):+.2f}%：卖出/切换窗口")
        else:
            parts.append(
                f"折溢价 {prem:+.3f}% 处于 {float(cf['discount_arb_min']):+.2f}%~+{float(cf['premium_trim']):.2f}% 正常区间"
            )
    else:
        parts.append("折溢价数据缺失")
    y, rr, sp = (_num(row.get(k)) for k in ("cash_yield_short_ann", "cash_repo_rate", "cash_repo_spread_bp"))
    if y is not None:
        txt = f"20日年化 {y:.2f}%"
        if rr is not None:
            txt += f" vs {cf['repo_symbol']} {rr:.2f}%" + (f"（{sp:+.0f}bp）" if sp is not None else "")
        parts.append(txt)
    if row.get("cash_credit_shock") is not None and bool(row.get("cash_credit_shock")):
        parts.append("⚠近250日出现单日 ≤ -0.20% 的信用/流动性冲击")
    parts.append("新股申购日历未接入，打新期折价/申购结束溢价窗口按折溢价阈值近似、需人工复核")
    return "；".join(parts)


def _pick_keep(a: dict, b: dict, has_targets: bool, has_holdings: bool) -> tuple[dict, dict, str]:
    """重复配置取舍：权重 -> 估值 -> 费率 -> 代码稳定性。返回 (保留, 清仓, 依据说明)。"""
    # 1) 权重：有目标权重时先比目标权重，否则比当前权重
    if has_targets:
        aw, bw = _num(a.get("target_weight")) or 0.0, _num(b.get("target_weight")) or 0.0
        if abs(aw - bw) > 1e-9:
            basis = f"权重：目标权重 {aw:.1f}% vs {bw:.1f}%"
            return (a, b, basis) if aw > bw else (b, a, basis)
    acw, bcw = _num(a.get("current_weight")) or 0.0, _num(b.get("current_weight")) or 0.0
    if abs(acw - bcw) > 1e-9:
        basis = f"权重：当前权重 {acw:.2f}% vs {bcw:.2f}%"
        return (a, b, basis) if acw > bcw else (b, a, basis)
    # 2) 估值：PE 分位低者保留；缺失时按状态排序（低估 > 合理 > 偏高 > 高估）
    ape, bpe = _num(a.get("pe_pct")), _num(b.get("pe_pct"))
    if ape is not None and bpe is not None and abs(ape - bpe) > 1e-9:
        basis = f"估值：PE分位 {ape:.1f}% vs {bpe:.1f}%（更低者保留）"
        return (a, b, basis) if ape < bpe else (b, a, basis)
    asr = _STATUS_RANK.get(str(a.get("status_tag") or ""), 9)
    bsr = _STATUS_RANK.get(str(b.get("status_tag") or ""), 9)
    if asr != bsr:
        basis = f"估值：状态「{a.get('status_tag') or '—'}」vs「{b.get('status_tag') or '—'}」"
        return (a, b, basis) if asr < bsr else (b, a, basis)
    # 3) 费率：综合费率低者保留
    af, bf = _num(a.get("fee_rate")), _num(b.get("fee_rate"))
    if af is not None and bf is not None and abs(af - bf) > 1e-9:
        basis = f"费率：综合费率 {af:.2f}% vs {bf:.2f}%（更低者保留）"
        return (a, b, basis) if af < bf else (b, a, basis)
    # 4) 稳定性兜底：代码小者保留
    basis = "权重/估值/费率均相同，按代码稳定性保留"
    return (a, b, basis) if str(a.get("code")) <= str(b.get("code")) else (b, a, basis)


def build_signals(diag: pd.DataFrame, cash: float, total_assets: float,
                  has_holdings: bool, has_targets: bool, rebalance_window: bool = False,
                  loss_pct: float | None = None, corr_warn: float | None = None) -> list[dict]:
    """按 P0–P6 优先级生成行动清单，每只标的最多一条（高优先级覆盖低优先级）。

    rebalance_window: 是否处于季度再平衡检查窗口（3/6/9/12 月，见 rules_config.REBALANCE）。
    loss_pct / corr_warn: 可选阈值覆盖（用于回测参数扫描），None 时取配置默认值。
    """
    rows = diag.to_dict("records")
    loss_limit = float(RC.STOP_LOSS["loss_pct"] if loss_pct is None else loss_pct)
    corr_limit = float(C.CORR_WARN if corr_warn is None else corr_warn)
    assigned: dict[str, dict] = {}

    def put(r: dict, priority: str, action: str, reason: str,
            amount: float | None = None, shares: float | None = None) -> None:
        code = r["code"]
        if code in assigned:
            return
        # 流动性差 ETF 拆分多日提示：仅在带金额建议时追加（流动性提示在前，不改变优先级与理由口径）
        if amount:
            tip = liquidity_tip(r.get("avg_amount_20d"))
            if tip:
                reason = f"{reason}；{tip}"
        assigned[code] = {
            "code": code,
            "name": r.get("name"),
            "priority": priority,
            "action": action,
            "reason": reason,
            "suggested_amount": amount,
            "suggested_shares": shares,
        }

    def mkt_value(r: dict) -> float | None:
        if not has_holdings:
            return None
        mv = _num(r.get("market_value"))
        return mv if mv and mv > 0 else None

    # ---------------- P0 淘汰池 / 止损清仓（双条件） ----------------
    for r in rows:
        mv = mkt_value(r)
        pnl = _num(r.get("pnl_pct"))
        w = _num(r.get("current_weight"))
        stop_confirmed = bool(r.get("stop_loss"))
        stop_soft = bool(r.get("stop_soft"))
        if not stop_confirmed and not stop_soft:
            # 未由 pipeline 预算的行（如离线构造）：现场按双条件判定
            stop_loss_v, stop_soft_v = stop_verdict(
                pnl, w, r.get("pe_pct"), r.get("above_ma20"), r.get("rsi6"), loss_pct=loss_limit)
            stop_confirmed, stop_soft = bool(stop_loss_v), bool(stop_soft_v)
        if r.get("type") == C.TYPE_ELIMINATE:
            reason = "标注为淘汰池"
            if mv:
                reason += f"，当前市值约 {mv:,.0f} 元"
            reason += "，建议清仓回收现金"
            put(r, "P0", "建议清仓", reason, round(mv, 2) if mv else None, None)
        elif stop_confirmed and (r.get("shares") or 0) > 0:
            pnl_txt = f"{pnl:.1f}%" if pnl is not None else "未知"
            w_txt = f"{w:.2f}%" if w is not None else "未知"
            pe_v = _num(r.get("pe_pct"))
            am = r.get("above_ma20")
            rsi_v = _num(r.get("rsi6"))
            trig: list[str] = []
            if pe_v is not None and pe_v > RC.STOP_LOSS["valuation_high_pct"]:
                trig.append(f"估值分位 {pe_v:.1f}% 高于 {RC.STOP_LOSS['valuation_high_pct']:.0f}%")
            if am is not None and not bool(am) and rsi_v is not None and rsi_v < RC.STOP_LOSS["trend_rsi_below"]:
                trig.append(
                    f"跌破20日均线且 RSI6 {rsi_v:.1f} 低于 {RC.STOP_LOSS['trend_rsi_below']:.0f}"
                )
            trigger_txt = "、".join(trig) if trig else "估值偏高或趋势破位（规则确认）"
            reason = (
                f"浮亏 {pnl_txt}（≤{loss_limit:.0f}%）且当前权重 {w_txt}（<{RC.STOP_LOSS['weight_max']:.0f}%），"
                f"同时{trigger_txt}：触发止损规则，自动并入淘汰池，"
                "建议清仓回收现金（不占用 P2 补仓）"
            )
            if mv:
                reason += f"；当前市值约 {mv:,.0f} 元"
            put(r, "P0", "建议清仓（止损）", reason, round(mv, 2) if mv else None, None)
        elif stop_soft and (r.get("shares") or 0) > 0:
            pnl_txt = f"{pnl:.1f}%" if pnl is not None else "未知"
            w_txt = f"{w:.2f}%" if w is not None else "未知"
            pe_pct = _num(r.get("pe_pct"))
            val_txt = (
                f"PE分位 {pe_pct:.1f}%（≤{RC.STOP_LOSS['valuation_high_pct']:.0f}%）"
                if pe_pct is not None else "估值分位数据缺失（不据此推断贵贱）"
            )
            reason = (
                f"浮亏 {pnl_txt}（≤{loss_limit:.0f}%）且当前权重 {w_txt}（<{RC.STOP_LOSS['weight_max']:.0f}%），"
                f"但{val_txt}且未出现趋势破位 → 估值处于合理/低估区间，不机械止损；"
                "降级为暂停补仓/观察（P0 触发条件：估值分位 >"
                f"{RC.STOP_LOSS['valuation_high_pct']:.0f}% 或 跌破20日均线且 RSI6 < {RC.STOP_LOSS['trend_rsi_below']:.0f}）"
            )
            put(r, "P4", "暂停补仓/观察（止损降级）", reason)

    # ---------------- P1 相关性>阈值 的重复配置 -> 留哪只/清哪只（依据：权重 -> 估值 -> 费率） ----------------
    by_code = {r["code"]: r for r in rows}
    pairs = []
    seen_pairs: set[tuple[str, str]] = set()
    for r in rows:
        dc = r.get("dup_code")
        corr = _num(r.get("dup_corr"))
        if not dc or corr is None or corr <= corr_limit:
            continue
        key = tuple(sorted((str(r["code"]), str(dc))))
        if key in seen_pairs:
            continue
        seen_pairs.add(key)
        a, b = r, by_code.get(dc)
        if b is None:
            continue
        pairs.append((corr, a, b))
    pairs.sort(key=lambda x: -x[0])
    dropped: set[str] = set()
    keep_notes: dict[str, list[str]] = {}
    for corr, a, b in pairs:
        ca, cb = a["code"], b["code"]
        # 其中一只已被 P0/P1 处置：另一只保留，并记录结论（保证每对都有「留/清」结论）
        if ca in assigned or cb in assigned:
            kept, gone = (b, a) if ca in assigned else (a, b)
            keep_notes.setdefault(kept["code"], []).append(
                f"与 {gone.get('name')}({gone['code']}) 相关性 {corr:.2f} > {corr_limit:.2f} → 保留本只"
                f"（{gone['code']} 已由 {assigned[gone['code']]['priority']} 处置）"
            )
            continue

        # ---- 保护规则（不参与自动 P1 清仓）：人工保护名单 + 角色保护（成长矛不与宽基互清）----
        protect_reasons: list[str] = []
        if ca in RC.PROTECT_CODES or cb in RC.PROTECT_CODES:
            protect_reasons.append(f"人工保护名单（{'/'.join(RC.PROTECT_CODES)}）")
        a_g, b_g = ca in RC.ROLE_GROWTH, cb in RC.ROLE_GROWTH
        a_b, b_b = ca in RC.ROLE_BROAD, cb in RC.ROLE_BROAD
        if (a_g and b_b) or (b_g and a_b):
            protect_reasons.append("角色保护（成长矛不与宽基互清）")
        if protect_reasons:
            for x, y in ((a, b), (b, a)):
                keep_notes.setdefault(x["code"], []).append(
                    f"与 {y.get('name')}({y['code']}) 相关性 {corr:.2f} > {corr_limit:.2f} → "
                    f"{' + '.join(protect_reasons)}，跳过 P1，持有观察"
                )
            continue

        keep, drop, basis = _pick_keep(a, b, has_targets, has_holdings)
        dpnl = _num(drop.get("pnl_pct"))
        mv = mkt_value(drop)
        dropped.add(drop["code"])
        # ---- 盈利止盈优先：重复项浮盈 >20% -> P5 止盈减半（不清仓）；浮盈 0~20% -> P1 重复+盈利止盈 ----
        if dpnl is not None and dpnl > RC.PROFIT_TAKE_PCT:
            sh = _num(drop.get("shares")) or 0.0
            half = int(sh // 2 // 100 * 100) if sh >= 200 else int(sh // 2)
            amt = round(half * (_num(drop.get("price")) or 0.0), 2) if half else None
            reason = (
                f"与 {keep.get('name')}({keep['code']}) 相关性 {corr:.2f} > {corr_limit:.2f}，属重复配置；"
                f"浮盈 {dpnl:+.1f}% > {RC.PROFIT_TAKE_PCT:.0f}%，按「盈利止盈优先」处理：不清仓，"
                f"建议止盈减半（约 {half:,} 份），保留 {keep.get('name')}({keep['code']})；依据：{basis}"
            )
            put(drop, "P5", "止盈减半（重复+盈利止盈）", reason, amt, half or None)
            keep_notes.setdefault(keep["code"], []).append(
                f"与 {drop.get('name')}({drop['code']}) 相关性 {corr:.2f} > {corr_limit:.2f} → "
                f"{drop['code']} 浮盈 {dpnl:+.1f}% > {RC.PROFIT_TAKE_PCT:.0f}%，走 P5 止盈减半（不清仓），保留本只"
            )
        elif dpnl is not None and dpnl > 0:
            put(
                drop, "P1", "建议合并（重复+盈利止盈）",
                f"与 {keep.get('name')}({keep['code']}) 相关性 {corr:.2f} > {corr_limit:.2f}，属重复配置；"
                f"浮盈 {dpnl:+.1f}%（≤{RC.PROFIT_TAKE_PCT:.0f}%），按「重复+盈利止盈」处理 → "
                f"保留 {keep.get('name')}({keep['code']})，止盈清仓 {drop.get('name')}({drop['code']})；依据：{basis}",
                round(mv, 2) if mv else None, None,
            )
            keep_notes.setdefault(keep["code"], []).append(
                f"与 {drop.get('name')}({drop['code']}) 相关性 {corr:.2f} > {corr_limit:.2f} → "
                f"保留本只，止盈清仓 {drop['code']}（重复+盈利止盈，依据：{basis}）"
            )
        else:
            put(
                drop, "P1", "建议合并（清仓重复项）",
                f"与 {keep.get('name')}({keep['code']}) 相关性 {corr:.2f} > {corr_limit:.2f}，属重复配置 → "
                f"保留 {keep.get('name')}({keep['code']})，清仓 {drop.get('name')}({drop['code']})；依据：{basis}",
                round(mv, 2) if mv else None, None,
            )
            keep_notes.setdefault(keep["code"], []).append(
                f"与 {drop.get('name')}({drop['code']}) 相关性 {corr:.2f} > {corr_limit:.2f} → 保留本只，清仓 {drop['code']}（依据：{basis}）"
            )

    # ---------------- P2 低配补仓 / P3 超配减仓 ----------------
    blocked_qdii: set[str] = set()
    blocked_commodity: dict[str, str] = {}
    blocked_flow: dict[str, str] = {}
    blocked_broad: dict[str, str] = {}
    blocked_bluechip: dict[str, str] = {}
    blocked_growth: dict[str, str] = {}
    blocked_hangseng: dict[str, str] = {}
    blocked_cash: dict[str, str] = {}
    blocked_sector: dict[str, str] = {}
    commodity_codes = [str(c) for c in RC.COMMODITY_FRAMEWORK["codes"]]
    flow_codes = [str(c) for c in RC.ETF_FLOW_FRAMEWORK["codes"]]
    broad_codes = [str(c) for c in RC.BROAD_FLOW_FRAMEWORK["codes"]]
    bluechip_codes = [str(c) for c in RC.BLUECHIP_FRAMEWORK["codes"]]
    growth_codes = [str(c) for c in RC.GROWTH_FRAMEWORK["codes"]]
    hangseng_codes = [str(c) for c in RC.HANGSENG_FRAMEWORK["codes"]]
    cash_codes = [str(c) for c in RC.CASH_FRAMEWORK["codes"]]
    sector_codes = [str(c) for c in RC.SECTOR_FRAMEWORK["codes"]]
    if has_holdings and has_targets:
        for r in rows:
            if r["code"] in assigned:
                continue
            dev = _num(r.get("deviation"))
            if dev is None:
                continue
            price = _num(r.get("price"))
            cur = _num(r.get("current_weight")) or 0.0
            tgt = _num(r.get("target_weight")) or 0.0
            status = r.get("status_tag")
            if dev <= -C.DEVIATION_WARN and (status in ("低估", "合理") or str(r["code"]) in commodity_codes
                                             or str(r["code"]) in flow_codes
                                             or str(r["code"]) in broad_codes
                                             or str(r["code"]) in bluechip_codes
                                             or str(r["code"]) in growth_codes
                                             or str(r["code"]) in hangseng_codes
                                             or str(r["code"]) in cash_codes
                                             or str(r["code"]) in sector_codes):
                # QDII 分层买入闸门：溢价分位 + 净值MA20走平 + RSI14 超卖回升，缺一不可
                # 港股宽基（159920）由自有框架接管买入闸门（折价≤0% 替代 min(1%, Q20)），QDII 高溢价减仓仍作兜底
                gate_note = ""
                if r.get("is_qdii") and str(r["code"]) not in hangseng_codes:
                    allowed, gate_note = qdii_buy_gate_verdict(r)
                    if _num(r.get("premium_rate")) is None:
                        blocked_qdii.add(r["code"])
                    if not allowed:
                        continue
                # 商品 ETF 买卖点框架：溢价 + 净值MA20 + 金价企稳，三条件 AND
                if str(r["code"]) in commodity_codes:
                    allowed, gate_note = commodity_buy_gate_verdict(r)
                    if not allowed:
                        blocked_commodity[r["code"]] = gate_note
                        continue
                # 港股红利 ETF 买卖点框架：溢价 + 净值站稳MA20且平缓 + 资金流出放缓，AND
                if str(r["code"]) in flow_codes:
                    allowed, gate_note = flow_buy_gate_verdict(r)
                    if not allowed:
                        blocked_flow[r["code"]] = gate_note
                        continue
                # 宽基 ETF 买卖点框架：资金流出放缓 + 净值站稳MA20且不创新低 + PE分位<40%，AND
                if str(r["code"]) in broad_codes:
                    allowed, gate_note = broad_buy_gate_verdict(r)
                    if not allowed:
                        blocked_broad[r["code"]] = gate_note
                        continue
                # 蓝筹宽基 ETF 买卖点框架：资金净流入持续 + 净值站稳MA20且走平 + RSI超卖回升，AND
                if str(r["code"]) in bluechip_codes:
                    allowed, gate_note = bluechip_buy_gate_verdict(r)
                    if not allowed:
                        blocked_bluechip[r["code"]] = gate_note
                        continue
                # 成长宽基 ETF 买卖点框架：资金净流入持续 + RSI超卖回升 + 净值站稳MA20且走平，AND
                if str(r["code"]) in growth_codes:
                    allowed, gate_note = growth_buy_gate_verdict(r)
                    if not allowed:
                        blocked_growth[r["code"]] = gate_note
                        continue
                # 港股宽基 ETF 买卖点框架：主力资金流出收窄/转正 + 净值站稳MA20且走平 + 折价率≤0%，AND
                if str(r["code"]) in hangseng_codes:
                    allowed, gate_note = hangseng_buy_gate_verdict(r)
                    if not allowed:
                        blocked_hangseng[r["code"]] = gate_note
                        continue
                # 类现金 ETF 框架：折溢价 ≤0.02% + carry 不劣于回购基准
                if str(r["code"]) in cash_codes:
                    allowed, gate_note = cash_buy_gate_verdict(r)
                    if not allowed:
                        blocked_cash[r["code"]] = gate_note
                        continue
                # 行业主题 ETF 买卖点框架：RSI超卖回升 + 净值站稳MA20且走平 + 资金净流入持续扩大，AND
                if str(r["code"]) in sector_codes:
                    allowed, gate_note = sector_buy_gate_verdict(r)
                    if not allowed:
                        blocked_sector[r["code"]] = gate_note
                        continue
                gap = -dev / 100.0 * total_assets
                amt = min(gap, max(cash, 0.0))
                shares = int(amt // (price * 100) * 100) if price and price > 0 else 0
                actual = round(shares * price, 2) if shares else 0.0
                pe_txt = f"PE分位 {_num(r.get('pe_pct')):.1f}%" if _num(r.get("pe_pct")) is not None else "PE分位 数据缺失"
                reason = (
                    f"当前权重 {cur:.1f}%，目标 {tgt:.1f}%，偏离 {dev:+.1f}%；{pe_txt}，状态「{status}」，建议补仓"
                )
                if gate_note:
                    reason += f"；{gate_note}"
                if shares == 0:
                    reason += f"（可用现金 {cash:,.0f} 元不足买入 1 手）"
                # QDII 分批执行：单批 ≤ 计划金额 1/batches，不宜一次性满仓（rules_config.QDII_BUY_GATE）
                if shares > 0 and r.get("is_qdii"):
                    gate = RC.QDII_BUY_GATE
                    plan = min(gap, max(cash, 0.0))
                    cap = _batch_cap(plan, gate)
                    b_shares = int(cap // (price * 100) * 100)
                    if b_shares <= 0:
                        shares, actual = 0, 0.0
                        reason += (
                            f"；QDII 分批执行：单批上限（计划 {plan:,.0f} 元 ÷ {gate['batches']}）不足 1 手，本次不买"
                        )
                    elif b_shares < shares:
                        shares = b_shares
                        actual = round(shares * price, 2)
                        reason += (
                            f"；QDII 分批执行：本次为第 1 批，单批 ≤ 计划金额 1/{gate['batches']}"
                            f"（{actual:,.0f} 元），不宜一次性满仓"
                        )
                if rebalance_window:
                    reason += "；当前处于季度再平衡检查窗口（3/6/9/12月）"
                put(r, "P2", "建议补仓", reason, actual, shares)
                # QDII 分批计划信息（供 execution_batches 建批次：plan_batches=3、batch_amount=计划金额/3）
                if r.get("is_qdii") and shares > 0:
                    gate = RC.QDII_BUY_GATE
                    plan = round(min(gap, max(cash, 0.0)), 2)
                    assigned[r["code"]]["plan_batches"] = gate["batches"]
                    assigned[r["code"]]["plan_amount"] = plan
                    assigned[r["code"]]["batch_amount"] = round(plan / gate["batches"], 2)
            elif dev >= C.DEVIATION_WARN:
                amt = dev / 100.0 * total_assets
                if price and price > 0:
                    shares = int(amt // (price * 100) * 100)
                    if shares == 0:
                        shares = int(amt // price)
                    actual = round(shares * price, 2)
                else:
                    shares, actual = 0, round(amt, 2)
                if tgt <= 0:
                    action = "建议清仓（目标权重 0%）"
                    reason = f"当前权重 {cur:.1f}%，目标 0.0%，超配 {dev:+.1f} 个百分点（目标权重为 0）→ 建议清仓"
                    sec = RC.FRAMEWORK_SECTION_BY_CODE.get(str(r.get("code")))
                    if sec:
                        reason += (
                            f"；⚠️ 组合层 P3 清仓优先于 {sec} 买卖点框架信号"
                            "（框架买点满足也不得加仓/暂缓清仓，详见 §6.1 覆盖提醒）"
                        )
                else:
                    action = "建议减仓"
                    reason = f"当前权重 {cur:.1f}%，目标 {tgt:.1f}%，超配 {dev:+.1f} 个百分点，建议减仓"
                if rebalance_window:
                    reason += "；当前处于季度再平衡检查窗口（3/6/9/12月）"
                put(r, "P3", action, reason, actual, shares)

    # ---------------- P5 跨境 ETF 分层溢价回归 / 技术位减仓（触发任一即执行） ----------------
    # 置于替代锚 P4 之前：已持仓且处于极端高溢价时，优先给出「兑现/换平价同类」，而非仅「暂停买入」
    for r in rows:
        if r["code"] in assigned:
            continue
        verdict = qdii_exit_verdict(r)
        if verdict is None:
            continue
        action, reason = verdict
        sh = _num(r.get("shares")) or 0.0
        if "减半" in action:
            sh = int(sh // 2 // 100 * 100) if sh >= 200 else int(sh // 2)
        amt = round(sh * (_num(r.get("price")) or 0.0), 2) if sh else None
        put(r, "P5", action, reason, amt, sh or None)

    # ---------------- P5 商品 ETF 买卖点框架出场（MA50阻力 / 跌破前低 / 金价放量下跌，触发任一）----------------
    for r in rows:
        if str(r["code"]) not in commodity_codes or r["code"] in assigned:
            continue
        verdict = commodity_exit_verdict(r)
        if verdict is None:
            continue
        action, reason = verdict
        sh = _num(r.get("shares")) or 0.0
        if "减半" in action:
            sh = int(sh // 2 // 100 * 100) if sh >= 200 else int(sh // 2)
        amt = round(sh * (_num(r.get("price")) or 0.0), 2) if sh else None
        put(r, "P5", action, reason, amt, sh or None)

    # ---------------- P5 港股红利 ETF 买卖点框架出场（前高滞涨 / RSI14>70 / 资金流出加速，触发任一）----------------
    for r in rows:
        if str(r["code"]) not in flow_codes or r["code"] in assigned:
            continue
        verdict = flow_exit_verdict(r)
        if verdict is None:
            continue
        action, reason = verdict
        sh = _num(r.get("shares")) or 0.0
        if "减半" in action:
            sh = int(sh // 2 // 100 * 100) if sh >= 200 else int(sh // 2)
        amt = round(sh * (_num(r.get("price")) or 0.0), 2) if sh else None
        put(r, "P5", action, reason, amt, sh or None)

    # ---------------- P5 类现金 ETF（短融 511360）出场预警（信用冲击 / 溢价窗口，触发任一）----------------
    for r in rows:
        if str(r["code"]) not in cash_codes or r["code"] in assigned:
            continue
        verdict = cash_exit_verdict(r)
        if verdict is None:
            continue
        action, reason = verdict
        sh = _num(r.get("shares")) or 0.0
        if "减半" in action:
            sh = int(sh // 2 // 100 * 100) if sh >= 200 else int(sh // 2)
        amt = round(sh * (_num(r.get("price")) or 0.0), 2) if sh else None
        put(r, "P5", action, reason, amt, sh or None)

    # ---------------- P5 宽基 ETF 买卖点框架出场（阻力区滞涨 / 资金流出加速 / 跌破近期低点，触发任一）----------------
    for r in rows:
        if str(r["code"]) not in broad_codes or r["code"] in assigned:
            continue
        verdict = broad_exit_verdict(r)
        if verdict is None:
            continue
        action, reason = verdict
        sh = _num(r.get("shares")) or 0.0
        if "减半" in action:
            sh = int(sh // 2 // 100 * 100) if sh >= 200 else int(sh // 2)
        amt = round(sh * (_num(r.get("price")) or 0.0), 2) if sh else None
        put(r, "P5", action, reason, amt, sh or None)

    # ---------------- P5 蓝筹宽基 ETF（510300）买卖点框架出场（MA50阻力 / 资金净流入逆转 / RSI冲高拐头，触发任一）----------------
    for r in rows:
        if str(r["code"]) not in bluechip_codes or r["code"] in assigned:
            continue
        verdict = bluechip_exit_verdict(r)
        if verdict is None:
            continue
        action, reason = verdict
        sh = _num(r.get("shares")) or 0.0
        if "减半" in action:
            sh = int(sh // 2 // 100 * 100) if sh >= 200 else int(sh // 2)
        amt = round(sh * (_num(r.get("price")) or 0.0), 2) if sh else None
        put(r, "P5", action, reason, amt, sh or None)

    # ---------------- P5 成长宽基 ETF（159915）买卖点框架出场（MA20阻力 / RSI 50~60后拐头 / 资金净流入逆转，触发任一）----------------
    for r in rows:
        if str(r["code"]) not in growth_codes or r["code"] in assigned:
            continue
        verdict = growth_exit_verdict(r)
        if verdict is None:
            continue
        action, reason = verdict
        sh = _num(r.get("shares")) or 0.0
        if "减半" in action:
            sh = int(sh // 2 // 100 * 100) if sh >= 200 else int(sh // 2)
        amt = round(sh * (_num(r.get("price")) or 0.0), 2) if sh else None
        put(r, "P5", action, reason, amt, sh or None)

    # ---------------- P5 港股宽基 ETF（159920）买卖点框架出场（阻力区放量滞涨 / 资金流出加速 / 跌破近期低点，触发任一）----------------
    for r in rows:
        if str(r["code"]) not in hangseng_codes or r["code"] in assigned:
            continue
        verdict = hangseng_exit_verdict(r)
        if verdict is None:
            continue
        action, reason = verdict
        sh = _num(r.get("shares")) or 0.0
        if "减半" in action:
            sh = int(sh // 2 // 100 * 100) if sh >= 200 else int(sh // 2)
        amt = round(sh * (_num(r.get("price")) or 0.0), 2) if sh else None
        put(r, "P5", action, reason, amt, sh or None)

    # ---------------- P5 行业主题 ETF 买卖点框架出场（MA20阻力滞涨 / RSI修复后拐头 / 单日净流出≥1亿，触发任一）----------------
    for r in rows:
        if str(r["code"]) not in sector_codes or r["code"] in assigned:
            continue
        verdict = sector_exit_verdict(r)
        if verdict is None:
            continue
        action, reason = verdict
        sh = _num(r.get("shares")) or 0.0
        if "减半" in action:
            sh = int(sh // 2 // 100 * 100) if sh >= 200 else int(sh // 2)
        amt = round(sh * (_num(r.get("price")) or 0.0), 2) if sh else None
        put(r, "P5", action, reason, amt, sh or None)

    # ---------------- 替代锚触发的建议（优先级 P3/P4；不得低于 P4，见 anchors.evaluate） ----------------
    blocked_gate = (blocked_qdii | set(blocked_commodity) | set(blocked_flow)
                    | set(blocked_broad) | set(blocked_bluechip) | set(blocked_growth)
                    | set(blocked_hangseng) | set(blocked_cash) | set(blocked_sector))
    for r in rows:
        if r["code"] in assigned or r["code"] in blocked_gate:
            continue
        pri = r.get("anchor_priority")
        if str(r["code"]) in cash_codes and pri == "P6":
            # 类现金 ETF 的 P6 由下方统一生成（附带折溢价/carry/信用说明）
            continue
        act = r.get("anchor_action")
        if pri in ("P0", "P1", "P2", "P3", "P4", "P6") and act:
            reason = r.get("anchor_reason") or r.get("anchor_judge") or "替代锚触发"
            amount = shares = None
            buy_like = pri == "P3" and ("买入" in str(act) or "加仓" in str(act))
            if buy_like and r.get("is_qdii"):
                allowed, gate_note = qdii_buy_gate_verdict(r)
                if not allowed:
                    put(r, "P4", "暂停买入（QDII分层闸门）", f"{reason}；{gate_note}")
                    continue
                reason = f"{reason}；{gate_note}"
            if buy_like:
                price = _num(r.get("price"))
                cur = _num(r.get("current_weight")) or 0.0
                tgt = _num(r.get("target_weight")) or 0.0
                held = (_num(r.get("shares")) or 0) > 0
                if tgt <= 0 and not held:
                    reason += "；目标权重 0% 且无持仓，仅提示（不生成买入金额）"
                else:
                    gap = max(tgt - cur, 0.0) / 100.0 * total_assets
                    plan = min(gap, max(cash, 0.0))
                    gate = RC.QDII_BUY_GATE
                    cap = _batch_cap(plan, gate)
                    sh = int(cap // (price * 100) * 100) if price and price > 0 else 0
                    if sh <= 0:
                        reason += f"；可用现金 {cash:,.0f} 元不足买入 1 手或补仓额不足，本次不买"
                    else:
                        amt = round(sh * price, 2)
                        reason += (
                            f"；计划金额 {plan:,.0f} 元（min(补仓额, 可用现金, 目标权重上限)）"
                            f"，本次为第 1 批：{amt:,.0f} 元 / 约 {sh:,} 份（≤ 计划金额 1/{gate['batches']}）"
                        )
                        put(r, pri, act, reason, amt, sh)
                        assigned[r["code"]].update({
                            "plan_batches": gate["batches"],
                            "plan_amount": round(plan, 2),
                            "batch_amount": round(plan / gate["batches"], 2),
                        })
                        continue
            put(r, pri, act, reason, amount, shares)

    # ---------------- P4 跨境溢价闸门（分级 2%/5%/8%；未配置替代锚的 QDII 兜底） ----------------
    for r in rows:
        if r["code"] in assigned or not r.get("is_qdii"):
            continue
        prem = _num(r.get("premium_rate"))
        tier = RC.premium_tier(prem)
        if tier and tier.get("action_priority") and tier.get("action"):
            put(
                r, tier["action_priority"], tier["action"],
                f"溢价率 {prem:.2f}% → {tier['level']}（{tier['desc']}）；净值日期 {r.get('nav_date') or '未知'}",
            )

    # ---------------- P5 红利股息率过低 -> 提示止盈 ----------------
    for r in rows:
        if r["code"] in assigned:
            continue
        if r.get("is_dividend"):
            div = _num(r.get("dividend_yield"))
            if div is not None and div < C.DIV_YIELD_HIGH:
                put(r, "P5", "提示止盈/暂停买入", f"股息率 {div:.2f}% < {C.DIV_YIELD_HIGH:.0f}% 阈值，红利类估值偏高")

    # ---------------- P6 持有/观察 ----------------
    for r in rows:
        if r["code"] in assigned:
            continue
        if r["code"] in blocked_qdii:
            put(
                r, "P4", "暂停买入（QDII溢价率数据缺失）",
                "QDII 溢价率数据缺失（缺净值或市价），不推断，暂不给出买入建议；需人工确认溢价与汇率后再决定",
            )
            continue
        if r["code"] in blocked_commodity:
            put(
                r, "P4", "暂停买入（商品买卖点框架未满足）",
                f"{blocked_commodity[r['code']]}；当前以观望或极轻仓试探为宜",
            )
            continue
        if r["code"] in blocked_flow:
            put(
                r, "P4", "暂停买入（港股红利买卖点框架未满足）",
                f"{blocked_flow[r['code']]}；当前以持有观察为主，待资金流出明确放缓或转正",
            )
            continue
        if r["code"] in blocked_broad:
            put(
                r, "P4", "暂停买入（宽基买卖点框架未满足）",
                f"{blocked_broad[r['code']]}；当前反弹视为修复而非反转，待资金流出明确转正/收窄且净值站稳MA20后再加仓",
            )
            continue
        if r["code"] in blocked_bluechip:
            put(
                r, "P4", "暂停买入（蓝筹宽基买卖点框架未满足）",
                f"{blocked_bluechip[r['code']]}；当前处于「资金托底、技术磨底」阶段，"
                "待净值站稳MA20且RSI回升至40以上再考虑加仓",
            )
            continue
        if r["code"] in blocked_growth:
            put(
                r, "P4", "暂停买入（成长宽基买卖点框架未满足）",
                f"{blocked_growth[r['code']]}；估值低≠立即涨，当前处于「估值底+资金托底」"
                "与「技术面赶底」的博弈阶段，待 RSI 回升至 40 以上且净值站稳 MA20 再考虑加仓",
            )
            continue
        if r["code"] in blocked_hangseng:
            put(
                r, "P4", "暂停买入（港股宽基买卖点框架未满足）",
                f"{blocked_hangseng[r['code']]}；当前处于「底部震荡、资金持续流出」格局，"
                "待资金流出明确收窄或转正、且净值站稳MA20（折价≤0%）再考虑加仓",
            )
            continue
        if r["code"] in blocked_cash:
            put(
                r, "P4", "暂停买入（类现金框架未满足）",
                f"{blocked_cash[r['code']]}；闲置资金优先逆回购/货基，待折溢价或 carry 回到阈值内",
            )
            continue
        if r["code"] in blocked_sector:
            put(
                r, "P4", "暂停买入（行业主题买卖点框架未满足）",
                f"{blocked_sector[r['code']]}；当前抄底需极轻仓试探，待 RSI 回升至 40 以上且净值站稳 MA20 后再考虑",
            )
            continue
        status = r.get("status_tag")
        dev = _num(r.get("deviation"))
        if r.get("anchor_name"):
            reason = f"替代锚「{r.get('anchor_name')}」：{r.get('anchor_judge') or '—'}"
            if str(r["code"]) in cash_codes:
                reason += f"；{cash_status_note(r)}"
        elif status == "数据缺失":
            reason = "关键估值数据缺失，需人工确认；不据此推断低估或高估"
        elif status == "规则待定":
            reason = "该品类不套用估值分位规则（商品/长债），人工判断"
        elif status == "现金管理":
            reason = "现金替代品种，按现金管理，不参与估值择时"
        elif status == "高估":
            reason = f"状态「高估」（估值分位 > {C.PE_PCT_EXTREME:.0f}%），考虑部分止盈"
        elif status == "偏高":
            reason = f"状态「偏高」（估值分位 > {C.PE_PCT_HIGH:.0f}%），暂停买入、持有观察"
        else:
            if status == "低估":
                reason = "状态「低估」"
                if dev is not None:
                    reason += f"，权重偏离 {dev:+.1f} 个百分点（未达 ±{C.DEVIATION_WARN:.0f}% 再平衡阈值）"
                reason += "，持有观察"
            elif status == "合理":
                reason = "状态「合理」"
                if dev is not None:
                    reason += f"，权重偏离 {dev:+.1f} 个百分点"
                reason += "，持有观察"
            else:
                reason = f"状态「{status}」，持有观察"
        kn = keep_notes.get(r["code"])
        if kn:
            reason = f"{reason}；重复配置结论：{'；'.join(kn)}"
        put(r, "P6", "持有/观察", reason)

    out = sorted(assigned.values(), key=lambda s: (s["priority"], str(s["code"])))
    return out
