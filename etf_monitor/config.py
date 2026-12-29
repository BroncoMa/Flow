"""全局配置：路径、默认标的池、指数映射与规则阈值。"""

from pathlib import Path

from . import rules_config as RC

APP_NAME = "ETF 核心卫星配置与监控工具"
BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
CACHE_DIR = DATA_DIR / "cache"
EXPORT_DIR = DATA_DIR / "exports"
DB_PATH = DATA_DIR / "etf_monitor.db"

# ---------------------------------------------------------------------------
# 默认标的池（2026-12-21 持仓快照，13 只；恒生科技、自由现金流已清仓）
# index_code 为估值所用的跟踪指数代码（中证系可直接取 PE/股息率；留空表示无估值源）
# ---------------------------------------------------------------------------
DEFAULT_POOL = [
    {"code": "513920", "name": "央企40", "index_code": ""},
    {"code": "511360", "name": "短融ETF", "index_code": ""},
    {"code": "510500", "name": "500ETF", "index_code": "000905"},
    {"code": "515070", "name": "AI智能", "index_code": "930713"},
    {"code": "561380", "name": "电网ETF", "index_code": "931994"},
    {"code": "510300", "name": "300ETF", "index_code": "000300"},
    {"code": "511130", "name": "国债30年", "index_code": ""},
    {"code": "589000", "name": "科创综指", "index_code": "000680"},
    {"code": "159513", "name": "纳指大成", "index_code": ""},
    {"code": "159915", "name": "创业板", "index_code": "399006"},
    {"code": "518680", "name": "金ETF", "index_code": ""},
    {"code": "159866", "name": "日经ETF", "index_code": ""},
    {"code": "159920", "name": "恒生ETF", "index_code": ""},
]

# 指数为代理（非 ETF 直接跟踪）时的说明，会写入诊断备注与日报
PROXY_NOTES = {
    "561380": "代理：中证电网设备主题指数(931994)（原指数恒生A股电网设备无本地估值源）",
    "159915": "PE 为创业板50代理指数 + 月度估值序列口径，与创业板指基日分位不同，不可直接对比历史极低值",
}

# 常见 ETF -> 跟踪指数代码（新增标的时若未填 index_code 可自动带出）
INDEX_MAP = {
    "510300": "000300",
    "510500": "000905",
    "510050": "000016",
    "512100": "000852",
    "515070": "930713",
    "589000": "000680",
    "588000": "000688",
    "159915": "399006",
    "159949": "399673",
    "510880": "000015",
    "515180": "000922",
    "512890": "000922",
    "159326": "931994",
    "561380": "931994",
    # 卫星池行业 ETF（映射仅用于估值分位；无数据源时自动缺失降级）
    "159928": "000932",
    "512170": "399989",
    "512480": "990001",
    "512800": "399986",
    "515220": "399998",
    "159611": "000993",
    "512880": "399975",
    "512660": "399967",
    "515030": "399976",
    "515790": "931151",
}

# 乐咕乐股指数 PE/PB（月度历史）支持的指数
LEGU_SYMBOL = {
    "000016": "上证50",
    "000300": "沪深300",
    "000905": "中证500",
    "000852": "中证1000",
    "000015": "上证红利",
    "399673": "创业板50",
}

# 没有直接数据源、用代理指数估值的映射（页面与日报中会显式标注“代理”）
LEGU_PROXY = {
    "399006": "创业板50",  # 创业板指 -> 以创业板50 月度估值作为代理
}

# 行动/诊断类型
TYPE_CORE = "core"
TYPE_SATELLITE = "satellite"
TYPE_ELIMINATE = "eliminate"
TYPE_UNCLASSIFIED = "unclassified"

TYPE_LABELS = {
    TYPE_CORE: "核心",
    TYPE_SATELLITE: "卫星",
    TYPE_ELIMINATE: "淘汰",
    TYPE_UNCLASSIFIED: "未分类",
}
LABEL_TO_TYPE = {v: k for k, v in TYPE_LABELS.items()}

# ---------------------------------------------------------------------------
# 规则阈值（PRD 6.1 / 6.2）
# ---------------------------------------------------------------------------
PE_PCT_LOW = 30.0        # <30% 低估
PE_PCT_HIGH = 70.0       # >70% 偏高
PE_PCT_EXTREME = 90.0    # >90% 高估
DIV_YIELD_LOW = 5.0      # 股息率 >=5% 低估
DIV_YIELD_HIGH = 4.0     # 股息率 <4% 偏高；4%~5% 合理
# 港股通红利类（如 513920 港股通央企红利）股息率中枢长期高于 A 股红利指数约 1pp，
# 若直接套用 A 股阈值会长期停留在「低估」，故单列口径（仅在 DIV_YIELD_OVERRIDES 中显式引用）
DIV_YIELD_HK_LOW = 5.5
DIV_YIELD_HK_HIGH = 4.5
DIV_YIELD_OVERRIDES = {
    "513920": {"low": DIV_YIELD_HK_LOW, "high": DIV_YIELD_HK_HIGH,
               "reason": "港股通央企红利股息率中枢高于 A 股红利指数约 1pp"},
}


def div_thresholds(code: str) -> tuple[float, float]:
    """返回 (低估阈值, 偏高阈值)；港股红利等特例见 DIV_YIELD_OVERRIDES。"""
    ov = DIV_YIELD_OVERRIDES.get(str(code))
    if ov:
        return float(ov["low"]), float(ov["high"])
    return float(DIV_YIELD_LOW), float(DIV_YIELD_HIGH)
# QDII 溢价分级（2% / 5% / 8% / 10%，见 rules_config.PREMIUM_TIERS）
# 跨境 ETF 三档：<8% 优选 / 8%~10% 观望 / >=10% 放弃
PREMIUM_NOTICE = 2.0     # >2% 溢价关注
PREMIUM_WARN = 5.0       # >5% 高溢价警告
PREMIUM_STRONG = 8.0     # >=8% 观望（原 >8% 强溢价警告已被三档覆盖）
PREMIUM_ABANDON = 10.0   # >=10% 放弃
CORR_WARN = 0.9          # 250日相关性 >0.9 视为重复配置（主判据）
CORR_SHORT_WARN = 0.95   # 60日短周期相关性仅作「观察」提示，不触发 P1 清仓
DEVIATION_WARN = RC.REBALANCE["deviation_pp"]   # 权重偏离 ±5pp 触发再平衡
REBALANCE_QUARTER_MONTHS = RC.REBALANCE["quarter_months"]  # 季度再平衡检查窗口

# 历史分位窗口
PCT_PREFER_YEARS = 5
PCT_MIN_YEARS = 3

# 诊断表字段顺序
DIAG_COLUMNS = [
    "date", "code", "name", "type", "index_code",
    "price", "nav", "nav_date", "nav_source", "ths_snapshot_price", "ths_snapshot_time",
    "shares", "cost_price",
    "market_value", "current_weight", "target_weight", "deviation",
    "pe", "pe_pct", "pe_window", "pb", "pb_pct", "pb_window",
    "dividend_yield", "erp", "erp_pct",
    "max_drawdown_250d", "rsi6", "corr_60d", "corr_250d", "dup_code", "dup_corr",
    "premium_rate", "premium_grade",
    "pnl_amount", "pnl_pct",
    "anchor_name", "anchor_value", "anchor_judge", "anchor_state",
    "anchor_priority", "anchor_action", "anchor_reason",
    "fund_scale", "avg_amount_20d", "tracking_error", "tracking_difference",
    "quality_grade", "quality_note", "fee_rate", "fee_tip",
    "stop_loss", "stop_soft", "grid_up_pct", "grid_down_pct",
    "ret_20d", "ret_60d", "excess_60d", "above_ma20", "pool_type",
    "rsi14", "rsi14_rebound", "rsi14_prev", "rsi14_recent_min", "rsi14_fade", "daily_chg_pct",
    "nav_ma20", "nav_ma20_slope_pct",
    "ma50", "low_60d", "nav_low_20d", "volume_ratio_20d", "au_date", "au_daily_chg_pct",
    "au_stabilized", "au_big_drop_volume", "premium_q20_1y", "premium_rank_1y",
    "high_120d", "flow_date", "share_latest", "flow_1d_wan", "flow_5d_wan",
    "flow_prev5_wan", "flow_inflow_streak", "flow_outflow_streak",
    "flow_20d_wan", "share_ytd_chg_pct", "flow_eased", "flow_accel",
    "main_flow_date", "main_flow_1d_wan", "main_flow_5d_wan", "main_flow_prev5_wan",
    "main_flow_10d_wan", "main_flow_inflow_streak", "prior_low_20d",
    "cash_yield_short_ann", "cash_yield_long_ann", "cash_yield_year_ann",
    "cash_repo_rate", "cash_repo_spread_bp", "cash_worst_day_pct",
    "cash_worst_day_date", "cash_credit_shock",
    "fx_code", "fx_rate", "fx_date", "fx_ret_pct", "index_ret_pct",
    "iopv_est", "iopv_date", "premium_basis", "premium_lag", "premium_iopv",
    "subscribe_status", "redeem_status",
    "status_tag", "tags", "data_date", "valuation_date", "notes",
    "is_dividend", "is_qdii", "is_bond", "is_commodity",
]
