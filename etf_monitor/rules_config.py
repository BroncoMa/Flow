"""规则配置文件（集中管理，便于审阅与增删）。

来源：
- QDII 溢价分级 2% / 5% / 8%：抽取自 docs/ETF_SKILL.md §5.2「溢价率警戒线」并增加 8% 强警告档（本项目原阈值）。
- 再平衡阈值：抽取自 §4.1「再平衡触发条件」（时间触发：每季度；偏离触发：单一资产偏离目标权重 > 5%）
  与 §6.3「再平衡频率与交易成本权衡」。
- ETF 质量门槛：抽取自 §2.1 跟踪误差评级、§2.4 流动性指标、§2.6 规模门槛、§3.1 同类 ETF 比较框架。

明确忽略（按需求不纳入）：§4.2 行业轮动、§4.4 杠杆/反向、§4.5 套利、§5.3 分级基金、§7.4 资金流。
§7 的 Tushare 取数代码仅作为数据层参考，已在 datasource.DataSource 中映射为本地 AKShare 适配方法，
不引入 tushare 依赖。
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# 1) QDII 溢价分级（%）
#    按溢价率从高到低匹配：premium > min 即命中该档；都不命中则为「溢价正常」（<2%）
# ---------------------------------------------------------------------------
PREMIUM_TIERS = [
    {
        "min": 8.0,
        "level": "强溢价警告",
        "action_priority": "P4",
        "action": "暂停场内买入/等待",
        "desc": ">8% 极端溢价，净值回落+溢价收窄双杀风险",
    },
    {
        "min": 5.0,
        "level": "高溢价警告",
        "action_priority": "P4",
        "action": "暂停场内买入/等待",
        "desc": "5%~8% 高溢价，存在显著买入风险",
    },
    {
        "min": 2.0,
        "level": "溢价关注",
        "action_priority": "P4",
        "action": "谨慎加仓/等待回落",
        "desc": "2%~5% 溢价明显，入场需谨慎、等待回落",
    },
]
PREMIUM_NORMAL_LEVEL = "溢价正常"  # <2%：正常范围，可正常配置

# ---------------------------------------------------------------------------
# 1.1) QDII 增持闸门（增持阶段：溢价回落至 3% 以内才分批买入，理想 1%~2%；不宜一次性满仓）
#      适用于 159513 等跨境 ETF；告警分级（2/5/8）负责提示风险，本闸门负责「能否买、怎么买」
# ---------------------------------------------------------------------------
QDII_BUY_GATE = {
    "allow_max": 3.0,           # 溢价率 ≤3% 才允许买入
    "ideal_min": 1.0,           # 理想买入区下沿
    "ideal_max": 2.0,           # 理想买入区上沿
    "batches": 3,               # 分批次数（每批 ≤ 计划金额的 1/3）
    "batch_ratio": 0.34,        # 单批占计划买入金额上限
}


def premium_tier(premium_pct: float | None) -> dict | None:
    """按溢价率返回命中的档位字典；premium_pct 为 None 返回 None。"""
    if premium_pct is None:
        return None
    for tier in PREMIUM_TIERS:
        if premium_pct > tier["min"]:
            return tier
    return {
        "min": None,
        "level": PREMIUM_NORMAL_LEVEL,
        "action_priority": None,
        "action": None,
        "desc": "<2% 正常范围，可正常配置",
    }


# ---------------------------------------------------------------------------
# 2) 再平衡（诊断引擎）
# ---------------------------------------------------------------------------
REBALANCE = {
    "deviation_pp": 5.0,               # 单一资产偏离目标权重 >5pp 触发补仓/减仓（P2/P3）
    "quarter_months": (3, 6, 9, 12),   # 季度时间触发：季末月进入再平衡检查窗口
}


def in_rebalance_window(month: int | None) -> bool:
    """判断给定月份是否处于季度再平衡检查窗口。"""
    return month is not None and int(month) in REBALANCE["quarter_months"]


# ---------------------------------------------------------------------------
# 3) ETF 质量门槛（规模 / 成交额 / 跟踪误差）
#    每项按阈值从高到低匹配；level: pass=通过 / warn=注意 / fail=不达标
# ---------------------------------------------------------------------------
QUALITY_RULES = {
    "scale_yi": [  # 基金规模（亿元），§2.6
        {"min": 100.0, "label": "旗舰", "level": "pass"},
        {"min": 10.0, "label": "充足", "level": "pass"},
        {"min": 2.0, "label": "正常", "level": "warn"},
        {"min": 0.0, "label": "偏小（<2亿，清盘/流动性风险）", "level": "fail"},
    ],
    "avg_amount_yi": [  # 20 日日均成交额（亿元），§2.4（宽基>1亿，行业>2000万）
        {"min": 1.0, "label": "充足", "level": "pass"},
        {"min": 0.2, "label": "一般", "level": "warn"},
        {"min": 0.0, "label": "偏低（<2000万）", "level": "fail"},
    ],
    "tracking_error_pct": [  # 年化跟踪误差（%），§2.1（越小越好，用 max 反向匹配）
        {"max": 0.2, "label": "优秀", "level": "pass"},
        {"max": 0.5, "label": "合格", "level": "warn"},
        {"max": 999.0, "label": "较差（>0.5%）", "level": "fail"},
    ],
}

# 质量总评：任一 fail -> 不达标；否则任一 warn -> 合格；否则有缺失 -> 部分缺失；否则 优质
QUALITY_GRADES = {
    "fail": "不达标",
    "warn": "合格",
    "missing": "部分缺失",
    "pass": "优质",
    "none": "数据缺失",
}
