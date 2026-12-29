"""替代估值锚模块：为不适用 PE 分位的品种提供替代锚、阈值规则与降级逻辑。

设计约束（用户需求）：
- 不引入付费 API；只用本地已有数据或免费外部源（AKShare 可得的国债收益率、COMEX 金价、QDII 溢价率、手工股息率覆盖）。
- 规则全部集中在 ANCHOR_RULES 字典里，后续增删品种或调阈值只改这里。
- 替代锚触发的行动优先级不得低于 P4（P3 可加仓 属于更高优先级，允许）。
- 数据缺失时一律降级为「持有/观察，需人工确认」，不做强行推断。
"""

from __future__ import annotations

from . import config as C
from . import rules_config as RC

# ---------------------------------------------------------------------------
# 规则表
#   anchor_name : 诊断表「替代锚名称」
#   type        : 评估器类型（见 _EVALUATORS）
#   params      : 阈值
#   actions     : 判断结果 -> (优先级, 行动文案)；未列出的结果只给状态、行动落到 P6 持有/观察
#   fallback_note: 数据缺失时的降级说明
# ---------------------------------------------------------------------------
ANCHOR_RULES: dict[str, dict] = {
    "159513": {
        "anchor_name": "QDII溢价率（主锚）",
        "type": "qdii_premium",
        # 分级阈值 8% / 5% / 2% 来自 rules_config.PREMIUM_TIERS（ETF_SKILL §5.2 + 本项目强警告档）
        "params": {"strong": 8.0, "warn": 5.0, "notice": 2.0, "pe_low": 26.0},
        # 买入闸门（≤3% 才买、理想 1%~2%、分批 ≤1/3）来自 rules_config.QDII_BUY_GATE
        "actions": {
            "暂停买入": ("P4", "暂停场内买入/等待"),
            "分批买入": ("P3", "分批买入（每批 ≤ 计划金额 1/3）"),
        },
        "fallback_note": "降级为持有/观察，需人工确认溢价与汇率",
        "aux_note": "辅锚 纳指100 PE-TTM：待补数据源（PE<26 且溢价<2% 才升级为低估/P3 可加仓）",
    },
    "159866": {
        "anchor_name": "日经225 12个月远期P/E分位",
        "type": "missing",
        "params": {"low": 10.0, "high": 50.0},
        "actions": {"低估": ("P3", "可加仓"), "偏高": ("P4", "暂停买入/提示止盈")},
        "fallback_note": "降级为持有/观察，需人工确认日元汇率",
        "aux_note": "日经225 远期P/E：待补数据源（免费源不可得）",
    },
    "159920": {
        "anchor_name": "恒生指数 PE + 股息率（主锚）",
        "type": "missing",
        "params": {"pe_pct_low": 50.0, "div_min": 3.5, "pe_pct_high": 70.0, "erp_pct_low": 20.0},
        "actions": {"偏高": ("P4", "暂停买入/提示止盈"), "吸引力显现": ("P3", "可加仓")},
        "fallback_note": "主锚（恒指 PE/股息率）数据源不可得，已由 §6.10 港股宽基 ETF 买卖点框架接管（不依赖恒指 PE/股息率），不再计入主锚降级/需人工确认",
        "takeover": "§6.10 港股宽基 ETF 买卖点框架（底部震荡 + 主力资金流向）",
        "aux_note": "辅锚 恒指风险溢价分位（1/PE − 10Y美债）：待补数据源（缺恒指 PE）",
    },
    "513920": {
        "anchor_name": "股息率（直接锚）",
        "type": "dividend",
        # 阈值统一引用 config.div_thresholds(code)（港股红利专用口径见 config.DIV_YIELD_OVERRIDES）
        "params": {},
        "actions": {"偏高": ("P4", "暂停买入/提示止盈")},
        "fallback_note": "降级为持有/观察，需补股息率数据源（可在配置表填写「股息率覆盖%」）",
        "aux_note": "数据来源：配置表「股息率覆盖%」手工值（港股红利指数无本地免费源）",
    },
    "159201": {
        "anchor_name": "PCF（市现率）中位数 + 股息率",
        "type": "pcf_dividend",
        "params": {"pcf_low": 7.0, "pcf_high": 10.0, "div_min": 3.0, "div_only_min": 4.0},
        "actions": {"偏高": ("P4", "暂停买入/提示止盈")},
        "fallback_note": "降级为持有/观察，需补 PCF/股息率数据源",
        "aux_note": "PCF 中位数：待补数据源；股息率可用配置表「股息率覆盖%」",
    },
    "511130": {
        "anchor_name": "30年期国债收益率历史分位",
        "type": "cn30y_percentile",
        "params": {"low": 10.0, "high": 50.0},
        "actions": {"赔率极低": ("P4", "不追高")},
        "fallback_note": "降级为持有/观察，需人工确认 30Y 国债收益率数据源",
    },
    "511360": {
        "anchor_name": "现金管理（不估值）",
        "type": "cash",
        "params": {},
        "actions": {"现金管理": ("P6", "持有")},
        "fallback_note": "固定为现金管理",
    },
    "518680": {
        "anchor_name": "金价历史分位（主锚）+ 绝对价位（辅助）",
        "type": "gold",
        # 主判据为历史分位（相对口径）；绝对价位非平稳，仅作辅助参考，不作买卖触发
        "params": {"pct_high": 80.0, "pct_low": 20.0,
                   "ref_low": 3500.0, "ref_high": 4500.0, "real_rate": 2.0},
        "actions": {"偏高": ("P4", "暂停买入/提示止盈")},
        "fallback_note": "规则待定，持有/观察",
        "aux_note": "辅锚 10Y 实际利率 + 美元指数：待补数据源（免费源不可得）",
    },
}


def _fallback(rule: dict, value: str = "数据缺失", state: str = "降级") -> dict:
    return {
        "anchor_value": value,
        "anchor_judge": rule["fallback_note"],
        "anchor_state": state,
        "anchor_tag": "降级",
        "anchor_action_key": None,
    }


def _eval_qdii_premium(rule: dict, ctx: dict) -> dict:
    """QDII 溢价：2/5/8 告警分级负责提示风险；QDII_BUY_GATE 负责「能否买、怎么买」。

    - 溢价 >3%：暂停买入（P4）
    - 1%~2%：理想买入区，可分批买入（P3，每批 ≤ 计划金额 1/3）
    - 其余 ≤3%（<1% 或 2%~3%）：可小批分批买入（P3，非理想区）
    """
    prem = ctx.get("premium_rate")
    if prem is None:
        return _fallback(rule)
    val = f"{prem:.2f}%"
    aux = rule.get("aux_note", "")
    tier = RC.premium_tier(prem)
    level = tier["level"] if tier else RC.PREMIUM_NORMAL_LEVEL
    gate = RC.QDII_BUY_GATE
    lo, hi = gate["ideal_min"], gate["ideal_max"]
    # 有滚动溢价分位时，采用分层买入闸门（溢价 + 净值MA20 + RSI14 三重确认）
    if ctx.get("premium_q20_1y") is not None:
        from . import rules as R
        allowed, gate_txt = R.qdii_buy_gate_verdict(ctx)
        action_key = "分批买入" if allowed else "暂停买入"
        gate_txt = f"分层买入闸门：{gate_txt}"
    elif prem > gate["allow_max"]:
        gate_txt = f"买入闸门：暂停买入（需回落至 ≤{gate['allow_max']:.0f}%，理想 {lo:.0f}%~{hi:.0f}%）"
        action_key = "暂停买入"
    elif lo <= prem <= hi:
        gate_txt = f"买入闸门：理想买入区（{lo:.0f}%~{hi:.0f}%），可分批买入，每批 ≤ 计划金额 1/{gate['batches']}"
        action_key = "分批买入"
    else:
        gate_txt = (
            f"买入闸门：满足 ≤{gate['allow_max']:.0f}%（非理想区），可小批分批买入，"
            f"每批 ≤ 计划金额 1/{gate['batches']}，不宜一次性满仓"
        )
        action_key = "分批买入"
    basis = ctx.get("premium_basis")
    basis_txt = "（汇率+指数实时估算IOPV）" if basis == "iopv_est" else "（滞后净值口径）" if basis == "nav_lag" else ""
    return {
        "anchor_value": val,
        "anchor_judge": f"溢价率 {prem:.2f}%{basis_txt} → {level}；{gate_txt}；{aux}",
        "anchor_state": "已配置", "anchor_tag": level, "anchor_action_key": action_key,
    }


def _eval_missing(rule: dict, ctx: dict) -> dict:
    return _fallback(rule)


def _eval_dividend(rule: dict, ctx: dict) -> dict:
    """红利类股息率锚：阈值统一取 config.div_thresholds(code)（不再在 anchors 内硬编码）。"""
    div = ctx.get("div_yield")
    low, high = C.div_thresholds(str(ctx.get("_code") or ""))
    if div is None:
        return _fallback(rule)
    val = f"{div:.2f}%"
    if div >= low:
        return {
            "anchor_value": val,
            "anchor_judge": f"股息率 {div:.2f}% ≥ {low:.1f}% → 低估/可持有"
                            + (f"（{C.DIV_YIELD_OVERRIDES[str(ctx.get('_code'))]['reason']}）"
                               if str(ctx.get("_code")) in C.DIV_YIELD_OVERRIDES else ""),
            "anchor_state": "已配置", "anchor_tag": "低估", "anchor_action_key": None,
        }
    if div >= high:
        return {
            "anchor_value": val,
            "anchor_judge": f"股息率 {div:.2f}% 处于 {high:.1f}%~{low:.1f}% → 合理",
            "anchor_state": "已配置", "anchor_tag": "合理", "anchor_action_key": None,
        }
    return {
        "anchor_value": val,
        "anchor_judge": f"股息率 {div:.2f}% < {high:.1f}% → 偏高",
        "anchor_state": "已配置", "anchor_tag": "偏高", "anchor_action_key": "偏高",
    }


def _eval_pcf_dividend(rule: dict, ctx: dict) -> dict:
    div = ctx.get("div_yield")
    p = rule["params"]
    if div is None:
        return _fallback(rule)
    val = f"股息率 {div:.2f}%（PCF 缺失）"
    if div > p["div_only_min"]:
        return {
            "anchor_value": val,
            "anchor_judge": f"PCF 待补；仅股息率 {div:.2f}% > {p['div_only_min']}% → 合理偏低",
            "anchor_state": "已配置", "anchor_tag": "合理偏低", "anchor_action_key": None,
        }
    return {
        "anchor_value": val,
        "anchor_judge": f"PCF 待补；股息率 {div:.2f}% 未超过 {p['div_only_min']}%，无法判断 → 降级为持有/观察，需人工确认",
        "anchor_state": "降级", "anchor_tag": "降级", "anchor_action_key": None,
    }


def _eval_cn30y_percentile(rule: dict, ctx: dict) -> dict:
    cn30y = ctx.get("cn30y")
    p = rule["params"]
    if not cn30y or cn30y.get("value") is None:
        return _fallback(rule)
    y = cn30y["value"]
    pct1, pct3 = cn30y.get("pct_1y"), cn30y.get("pct_3y")
    avail = [x for x in (pct1, pct3) if x is not None]
    if not avail:
        return _fallback(rule)
    # 取近1年/近3年分位中的较小值：任一窗口处于底部 10% 即视为赔率极低；两窗口均 >50% 才算可配置
    pct = min(avail)
    val = f"30Y {y:.2f}%（近1年分位 {pct1 if pct1 is not None else '—'}% / 近3年分位 {pct3 if pct3 is not None else '—'}%）"
    if pct < p["low"]:
        return {
            "anchor_value": val,
            "anchor_judge": f"30Y 收益率分位 {pct:.1f}%（取近1年/近3年较小值）< {p['low']:.0f}% → 赔率极低，不追高",
            "anchor_state": "已配置", "anchor_tag": "赔率极低", "anchor_action_key": "赔率极低",
        }
    if pct > p["high"]:
        return {
            "anchor_value": val,
            "anchor_judge": f"30Y 收益率分位 {pct:.1f}%（取近1年/近3年较小值）> {p['high']:.0f}% → 可配置",
            "anchor_state": "已配置", "anchor_tag": "可配置", "anchor_action_key": None,
        }
    return {
        "anchor_value": val,
        "anchor_judge": f"30Y 收益率分位 {pct:.1f}%（取近1年/近3年较小值）处于 {p['low']:.0f}%~{p['high']:.0f}% → 中性，持有/观察",
        "anchor_state": "已配置", "anchor_tag": "中性", "anchor_action_key": None,
    }


def _eval_cash(rule: dict, ctx: dict) -> dict:
    return {
        "anchor_value": "—",
        "anchor_judge": "不估值，仅参与仓位/现金比例计算",
        "anchor_state": "已配置",
        "anchor_tag": "现金管理",
        "anchor_action_key": "现金管理",
    }


def _eval_gold(rule: dict, ctx: dict) -> dict:
    """黄金锚：优先用历史分位（相对口径，平稳）；绝对价位仅辅助，不作买卖触发。"""
    gold = ctx.get("gold")
    p = rule["params"]
    if not gold or gold.get("price") is None:
        return _fallback(rule, value="数据缺失", state="降级")
    price = float(gold["price"])
    abs_txt = f"{price:,.0f} 美元/盎司（{gold.get('date', '')}）"
    pct = gold.get("pct_3y")
    if pct is None:
        return {
            "anchor_value": f"{abs_txt}；历史分位数据缺失",
            "anchor_judge": "金价历史分位数据缺失；绝对价位非平稳，仅供参考，不作买卖触发",
            "anchor_state": "降级", "anchor_tag": "降级", "anchor_action_key": None,
        }
    pct = float(pct)
    val = f"{abs_txt}；近3年分位 {pct:.1f}%（绝对价位非平稳，仅供参考）"
    au_chg, au_vr = ctx.get("au_daily_chg_pct"), ctx.get("au_volume_ratio")
    au_txt = ""
    if au_chg is not None:
        au_txt = (
            f"；AU0({ctx.get('au_date') or '—'}) 日变动 {float(au_chg):+.2f}%"
            + (f"、量比 {float(au_vr):.2f}" if au_vr is not None else "")
            + ("、企稳确认" if ctx.get("au_stabilized") else "、未企稳")
            + ("、⚠放量下跌" if ctx.get("au_big_drop_volume") else "")
        )
    if pct > p["pct_high"]:
        return {
            "anchor_value": val,
            "anchor_judge": f"金价近3年分位 {pct:.1f}% > {p['pct_high']:.0f}% → 偏高（绝对价位非平稳，仅供参考）；{rule.get('aux_note', '')}{au_txt}",
            "anchor_state": "已配置", "anchor_tag": "偏高", "anchor_action_key": "偏高",
        }
    if pct < p["pct_low"]:
        return {
            "anchor_value": val,
            "anchor_judge": f"金价近3年分位 {pct:.1f}% < {p['pct_low']:.0f}% → 可关注（绝对价位非平稳，仅供参考）；{rule.get('aux_note', '')}{au_txt}",
            "anchor_state": "已配置", "anchor_tag": "可关注", "anchor_action_key": None,
        }
    return {
        "anchor_value": val,
        "anchor_judge": f"金价近3年分位 {pct:.1f}% 处于 {p['pct_low']:.0f}%~{p['pct_high']:.0f}% → 中性（绝对价位非平稳，仅供参考）；{rule.get('aux_note', '')}{au_txt}",
        "anchor_state": "已配置", "anchor_tag": "中性", "anchor_action_key": None,
    }


_EVALUATORS = {
    "qdii_premium": _eval_qdii_premium,
    "missing": _eval_missing,
    "dividend": _eval_dividend,
    "pcf_dividend": _eval_pcf_dividend,
    "cn30y_percentile": _eval_cn30y_percentile,
    "cash": _eval_cash,
    "gold": _eval_gold,
}


def evaluate(code: str, ctx: dict) -> dict | None:
    """对单只标的评估替代锚；未配置替代锚的返回 None。

    返回字段：anchor_name / anchor_value / anchor_judge / anchor_state /
             anchor_tag / anchor_priority / anchor_action / anchor_reason
    """
    rule = ANCHOR_RULES.get(code)
    if not rule:
        return None
    ctx = dict(ctx or {})
    ctx["_code"] = str(code)
    res = _EVALUATORS[rule["type"]](rule, ctx)
    action_key = res.get("anchor_action_key")
    pri, act = rule.get("actions", {}).get(action_key, (None, None)) if action_key else (None, None)
    # 约束：替代锚触发的建议优先级不得低于 P4（P5/P6 一律抬到 P4）；511360 为固定「持有」不受此限
    if pri in ("P5", "P6") and rule["type"] != "cash":
        pri = "P4"
    out = {
        "anchor_name": rule["anchor_name"],
        "anchor_value": res["anchor_value"],
        "anchor_judge": res["anchor_judge"],
        "anchor_state": res["anchor_state"],
        "anchor_tag": res["anchor_tag"],
        "anchor_priority": pri,
        "anchor_action": act,
        "anchor_reason": res["anchor_judge"] if pri else "",
    }
    if pri and pri not in ("P0", "P1", "P2", "P3", "P4", "P5", "P6"):
        out["anchor_priority"] = None
    return out
