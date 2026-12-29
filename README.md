# StreamLint · ETF 核心卫星配置与监控工具

> 个人自用的 ETF 核心-卫星配置诊断与行动清单工具（Streamlit + 本地规则引擎）。
> 本文件同时作为 **PRD 需求追踪文档**：每条需求带 ID、状态、规则位置与验证方式，便于后续迭代对照。
> 工具仅作个人决策脚手架，所有结论来自本地规则引擎，不构成投资建议。

---

## 1. 快速开始

```powershell
# 方式一：双击启动
启动界面.bat

# 方式二：命令行
C:\Users\machengguang\AppData\Local\Programs\Python\Python310\python.exe -m streamlit run app.py
# 浏览器访问 http://localhost:8501
```

依赖见 `requirements.txt`（streamlit / akshare / pandas / numpy / pyarrow / requests）；测试依赖见 `requirements-dev.txt`（pytest / pytest-cov）。

自动化测试（固定样例 fixture，不依赖外网、不修改生产库）：

```powershell
python -m pytest tests/ -q
```

首次使用：在页面「标的配置表」填写 **类型（核心/卫星/淘汰）、目标权重%、持仓份数、成本价**（513920 可另填「股息率覆盖%」）→ 点「保存配置」→ 点「刷新数据」（首次约 1~3 分钟，之后走缓存更快）。

### 目录结构

```
Streamlint/
├── app.py                    # Streamlit 单页：输入区 / 配置表 / 组合体检 / 市场状态 / 诊断区 / 行动区 / 网格 / 日报
├── 启动界面.bat               # 一键启动脚本
├── ETF_SKILL.md              # 参考知识库（只读，规则来源之一）
├── requirements.txt
├── requirements-dev.txt      # pytest / pytest-cov
├── etf_monitor/
│   ├── config.py             # 路径、默认标的池、指数映射、诊断表字段顺序
│   ├── rules_config.py       # ★ 规则配置总表（阈值、溢价分级、再平衡、质量门槛、替代锚、市场状态、RSI、网格）
│   ├── datasource.py         # AKShare 数据源适配 + 缓存 + 重试 + 降级
│   ├── metrics.py            # 分位 / ERP / 回撤 / 相关性 / 溢价 / 跟踪误差 / RSI
│   ├── anchors.py            # 替代估值锚模块（无 PE 分位品种）
│   ├── quality.py            # ETF 质量门槛评级（规模 / 成交额 / 跟踪误差）
│   ├── market_state.py       # 市场状态（三势战法 · 上证指数）
│   ├── grid.py               # 网格参考（基准价 ±20%、10 份，可配置）
│   ├── rules.py              # 状态标签 + P0–P6 行动清单
│   ├── portfolio.py          # 组合体检指标与告警
│   ├── pipeline.py           # 刷新流水线：拉数 → 算指标 → 打标签 → 出清单 → 落库
│   ├── report.py             # Markdown 日报（§1–§6）
│   └── storage.py            # SQLite（配置/持仓/快照/信号/执行批次）+ Parquet 缓存
├── tests/                    # pytest 自动化测试（固定 fixture，不连外网）
│   ├── conftest.py           # 13 只持仓快照 + 简化行情/估值 fixture + 临时库
│   └── test_rules.py / test_anchors.py / test_premium.py / test_portfolio.py
│       test_market_state.py / test_grid.py / test_batches.py
└── data/
    ├── etf_monitor.db        # SQLite：instruments / holdings / snapshots / signals / execution_batches / config
    ├── cache/                # Parquet 行情与估值缓存
    └── exports/              # Markdown 日报
```

---

## 2. 需求追踪总表（PRD）

状态图例：`[x]` 已实现并验证 · `[~]` 部分实现 / 有降级 · `[ ]` 未做

### 2.1 核心诊断与行动

| ID | 需求 | 状态 | 实现位置 | 说明 / 验证 |
|---|---|---|---|---|
| R-01 | 单页三栏：输入区、可编辑配置表、诊断区、行动区 | [x] | `app.py` | 另有组合体检、市场状态、网格参考、日报导出、快照对比 |
| R-02 | 诊断区：表格 + 逐只展开计算依据 | [x] | `app.py::_explain` | 展开项含估值、回撤、RSI6、相关性、溢价、替代锚、质量、备注 |
| R-03 | 状态标签：PE 分位 <30% 低估 / 30–70% 合理 / 70–90% 偏高 / >90% 高估 | [x] | `rules.py::classify`、`config.py` | 红利类用股息率：≥5% 低估 / 4–5% 合理 / <4% 偏高 |
| R-04 | 行动清单 P0–P6，每只标的最多一条（高优先级覆盖） | [x] | `rules.py::build_signals` | P0 清仓淘汰池；P1 合并重复配置（相关性>0.9）；P2 低配补仓；P3 超配减仓；P4 暂停/不追高；P5 红利止盈提示；P6 持有/观察 |
| R-05 | 每条建议带可追溯数值理由 | [x] | `rules.py` | 理由中写明权重/偏离/分位/溢价/收益率分位等 |
| R-06 | 补仓金额 ≤ 可用现金，按 100 份取整 | [x] | `rules.py` | P2 补仓逻辑 |
| R-07 | 组合体检（总仓位/现金比例/持仓数/前三大集中度/重复配置/浮动盈亏） | [x] | `portfolio.py`、`app.py` | 页面指标卡 + 告警列表 |
| R-08 | Markdown 日报导出（§1–§9，页面章节与日报一致） | [x] | `report.py` / `app.py` | `data/exports/etf_report_YYYY-MM-DD.md`（按报告生成日=持仓快照日命名） |
| R-09 | 历史快照对比（上周 vs 本周） | [x] | `app.py` | 需至少 2 次快照 |
| R-10 | 数据缺失不编造，显式标注「数据缺失」 | [x] | 全链路 | 接口失败重试 2 次 → 本地缓存 → 标缺失 |

### 2.2 数据源与存储

| ID | 需求 | 状态 | 实现位置 | 说明 |
|---|---|---|---|---|
| R-20 | AKShare 免费数据源（不引入付费 API） | [x] | `datasource.py` | 新浪 ETF 日线、中证指数历史/估值、乐咕 PB、中债/美债收益率、COMEX 金价、东财 ETF 列表/净值历史、同花顺基金份额、新浪上证指数 |
| R-21 | 失败重试 + 缓存降级 + 告警透出 | [x] | `datasource.py`、`app.py` | 页面顶部「数据源告警」折叠区 |
| R-22 | SQLite 持久化（配置/持仓/快照/信号） | [x] | `storage.py` | 旧库自动 `ALTER TABLE` 补列 |
| R-23 | 快照导出/落库后重开页面仍可看 | [x] | `storage.py`、`app.py` | `st.session_state` 初始化载入最近快照 |
| R-24 | Tushare 第 7 章取数仅作参考，映射到本地适配层，不引入 tushare 依赖 | [x] | `datasource.py::get_etf_list/get_etf_nav/get_etf_daily/get_index_daily` | 对应 `fund_basic/fund_nav/fund_daily/index_daily` |
| R-25 | QDII 净值缺失兜底 | [x] | `datasource.py`、`pipeline.py` | ETF 列表净值缺失 → 旧缓存 → 基金净值历史最新一条（159513 取 12-17 净值） |

### 2.3 替代估值锚（无 PE 分位品种）

| ID | 品种 | 主锚 / 规则 | 状态 | 说明 |
|---|---|---|---|---|
| R-30 | 159513 纳指100 | QDII 溢价率（+ 辅锚纳指100 PE-TTM 待补） | [x] | >3% 暂停买入；≤3% 分批买入（每批 ≤ 计划 1/3）；1%~2% 理想区；PE<26 且溢价<2% 升级低估/P3 待补数据源 |
| R-31 | 159866 日经ETF | 日经225 12个月远期P/E分位（<10% 低估 / 10–50% 合理 / >50% 偏高） | [~] | 数据源不可得 → 降级为持有/观察，需人工确认日元汇率 |
| R-32 | 159920 恒生ETF | 恒指 PE + 股息率（主锚）/ 风险溢价分位（辅锚） | [~] | 主锚数据源不可得，已由 §6.10 港股宽基 ETF 买卖点框架接管，不再计入「主锚降级 / 需人工确认」 |
| R-33 | 513920 港股通央企红利 | 股息率：>5.5% 低估 / 4.5–5.5% 合理 / <4.5% 偏高 | [~] | 用配置表「股息率覆盖%」手工值；未填则降级并提示补数据源 |
| R-34 | 159201 自由现金流 | PCF 中位数 + 股息率（PCF<7 且股息>3% 合理偏低；PCF>10 偏高；仅股息>4% 合理偏低） | [~] | 当前已清仓不在池；规则已配，PCF 待补 |
| R-35 | 511130 30年国债 | 30Y 国债收益率近1年/近3年分位（取较小值；<10% 赔率极低 P4 不追高；>50% 可配置） | [x] | 本地 `bond_zh_us_rate` 可得 |
| R-36 | 511360 短融ETF | 不估值：状态「现金管理」、行动固定「持有」 | [x] | 仅参与仓位/现金比例 |
| R-37 | 518680 金ETF | 金价（COMEX，美元/盎司）：<3500 可关注 / >4500 偏高；辅锚实际利率+美元指数 | [~] | 金价可得；实际利率/美元指数待补；3500–4500 中性 |
| R-38 | 替代锚输出：诊断表「替代锚名称/数值/判断」列、§5 配置状态清单、降级显式标注 | [x] | `anchors.py`、`pipeline.py`、`report.py`、`app.py` | 状态：已配置 / 降级 |
| R-39 | 替代锚触发建议优先级不得低于 P4（低估类 P3 允许） | [x] | `anchors.py::evaluate` | 非现金类 P5/P6 自动抬到 P4 |

### 2.4 规则配置抽取（ETF_SKILL.md）

| ID | 需求 | 状态 | 实现位置 | 说明 |
|---|---|---|---|---|
| R-40 | QDII 溢价分级 2%/5%/8%（后续扩展 10%） | [x] | `rules_config.py::PREMIUM_TIERS` | 见 §3.2 |
| R-41 | 跨境 ETF 溢价三档：<8% 优选 / 8–10% 观望 / ≥10% 放弃（覆盖原 >8% 警告） | [x] | `rules_config.py::QDII_PREMIUM_GRADE`、诊断表「溢价档位」列 | 159513 12.51% → 放弃 |
| R-42 | 再平衡阈值：偏离 >5pp 触发 + 季度触发（3/6/9/12 月检查窗口） | [x] | `rules_config.py::REBALANCE`、`rules.py`、`portfolio.py` | 季度窗口在 P2/P3 理由、组合体检、日报标注 |
| R-43 | ETF 质量门槛：规模 / 20日均成交额 / 跟踪误差 | [x] | `rules_config.py::QUALITY_RULES`、`quality.py` | 诊断表新增 4 列 + 质量备注 |
| R-44 | 规则集中配置，便于增删 | [x] | `rules_config.py` | 所有阈值集中一处 |
| R-45 | 明确忽略：4.2 行业轮动、4.4 杠杆、4.5 套利、5.3 分级基金、7.4 资金流 | [x] | — | 未引入 |

### 2.5 三势战法 · 市场状态 / RSI / 网格

| ID | 需求 | 状态 | 实现位置 | 说明 |
|---|---|---|---|---|
| R-50 | 市场状态：上证指数近 60 日日线，算 30日涨幅 / 30日振幅 / 60日跌幅 | [x] | `market_state.py`、`datasource.py::fetch_sse_index_hist` | 规则见 §3.6 |
| R-51 | 状态标签与建议：上涨趋势→大小盘轮动/跨境增强（仅提示）；震荡趋势→量化定投+网格；下跌趋势→防御/红利/现金 | [x] | `rules_config.py::MARKET_STATE`、`app.py`、`report.py §2` | 多条件同时命中优先级：下跌 > 上涨 > 震荡 |
| R-52 | 诊断表「RSI6」列；>80 标黄、>90 标红，仅辅助止盈提示，不自动生成卖出指令 | [x] | `metrics.py::rsi`、`app.py`（Styler）、`report.py §3` | 周期 6（可改 `rules_config.RSI`） |
| R-53 | 网格模块参数化：基准价 ±20%、10 份，可配置 | [x] | `grid.py`、`rules_config.py::GRID`、`app.py` 折叠区、`report.py §6` | 页面可调 ±% 与份数；仅参考价位 |
| R-54 | QDII 增持闸门：溢价 ≤3% 才买、理想 1%~2%、分批 ≤1/3、不一次满仓 | [x] | `rules_config.py::QDII_BUY_GATE`、`anchors.py`、`rules.py` P2 | 溢价 >3% 不补仓（转 P4 暂停买入） |
| R-55 | 明确不引入：20日涨跌幅排名买卖、行业轮动筛股、前5大重仓股均线 | [x] | — | 未引入 |

### 2.6 增量（PRD v0.2，2026-12-21）

| ID | 需求 | 状态 | 实现位置 | 说明 |
|---|---|---|---|---|
| R-64 | 止损/清仓规则并入 P0 淘汰池：单品种亏损 >20% 且权重 <3% → 自动标记淘汰池（P0），不占用 P2 | [x] | `rules_config.py::STOP_LOSS`、`pipeline.py`（stop_loss 标记）、`rules.py`（P0 止损清仓） | 实测 561380 电网ETF（-32.56%，权重 1.69%）触发 P0 清仓；标签「止损→淘汰池」 |
| R-65 | 重复配置 P1 结论补全：每对相关性 >0.9 输出「留哪只/清哪只」，依据 权重 → 估值 → 费率 | [x] | `rules.py::_pick_keep`、`rules.py` P1 块、`pipeline.py`（fee_rate） | 保留方在 P6 理由中记录结论；不再限制类型（未分类也可判定）；费率=管理费+托管费 |
| R-66 | 网格 per-symbol 覆盖：配置表新增 `grid_up_pct` / `grid_down_pct` 可选覆盖，默认继承全局 ±20%/10 份 | [x] | `storage.py`（instruments 列）、`app.py`（配置表两列）、`grid.py`（逐只覆盖） | 0=继承全局；创业板/科创可设 8%，红利/500 可设 5%；仅参考价位，不生成买卖指令 |

### 2.7 增量（PRD v0.3，2026-12-21）

| ID | 需求 | 状态 | 实现位置 | 说明 |
|---|---|---|---|---|
| R-67 | 目标权重默认种子（首次初始化写入；用户保存值不覆盖）：510500 12%、159915 8%、159513 10%、513920 8%、518680 11%、511360 12.5%、现金 23%，其余 0% | [x] | `rules_config.py::TARGET_WEIGHTS_SEED/TARGET_CASH_SEED`、`storage.py::apply_target_seed` | 页面保存后置 `targets_user_saved=1` 不再覆盖；实测生成 3 条 P3（159920/510300/511130 超配减仓）；低配偏离均未达 5pp，暂无 P2 |
| R-68 | P1 重复配置保护：人工保护名单 `PROTECT_CODES=["159915"]` + 角色保护（成长矛 159915/589000 不与宽基 510300/510500 互清） | [x] | `rules_config.py::PROTECT_CODES/ROLE_GROWTH/ROLE_BROAD`、`rules.py` P1 | 命中时跳过 P1，在 P6 记录「跳过 P1，持有观察」结论；159915 不再被清仓 |
| R-69 | P1 盈利止盈优先：重复项浮盈 >20% → P5 止盈减半（不清仓）；0~20% → P1「重复+盈利止盈」 | [x] | `rules_config.py::PROFIT_TAKE_PCT`、`rules.py` P1 | 515070（+32.6%）→ P5 止盈减半 1,600 份；159866（+17.7%）→ P1 重复+盈利止盈清仓 |
| R-70 | 盈亏/持仓口径对账：报告头部「快照日期 vs 行情日期」说明；组合体检市值/盈亏/只数统一以最新持仓快照为准并做差额提示 | [x] | `pipeline.py`（snapshot_date/market_data_date）、`portfolio.py`、`report.py §1/§2`、`app.py` | 已核验 DB：159201 已移出、513920 为 10000 份 @1.4925；报告标注行情日 12-18 早于快照日 12-21 口径可能滞后；差额 +551.32 元提示 |
| R-71 | 网格高单价排除：单价 >10 元（511130/511360）默认不参与 ±20%/10 份网格，报告 §6 标注「网格不适用/需手工调整」；手工填覆盖则 levels=3 且标注「仅参考」 | [x] | `rules_config.py::GRID.max_price`、`grid.py::high_price_excluded`、`report.py §6`、`app.py` | 511130（113.36 元，一手 11,336）、511360（114.30 元，一手 11,430）已排除并注明 |
| R-72 | 报告备注：159915 代理指数+月度序列口径说明；589000 新基金（数据窗口约 1.8 年 <2 年）TE 参考意义有限；513920 股息率缺失保留降级并提示填「股息率覆盖%」 | [x] | `config.py::PROXY_NOTES`、`pipeline.py`（新基金 TE 备注）、`anchors.py` | 见日报 §5 |

### 2.8 工程与运维

| ID | 需求 | 状态 | 说明 |
|---|---|---|---|
| R-60 | 一键启动入口（同 Flow 项目风格） | [x] | `启动界面.bat`：绝对路径 python → 启动 Streamlit 8501 → 延迟开浏览器；失败暂停提示 |
| R-61 | 项目迁移到 `D:\00_Individual\Streamlint` | [x] | 相对路径解析（`BASE_DIR`、`%~dp0`），无硬编码旧路径；旧目录已删除 |
| R-62 | 自动化测试套件 | [x] | `tests/`（25 用例，pytest 全部通过）：固定 13 只持仓快照 fixture，覆盖 P0–P6、角色保护、溢价五档/三档、替代锚降级、目标权重再平衡、网格排除、RSI、批次流转、市场状态；`requirements-dev.txt`；不依赖外网、不修改生产库 |
| R-63 | 分批执行批次状态跟踪（已执行第几批） | [x] | `storage.py::execution_batches` + `sync_batches`/`mark_batch_executed`/`cancel_batch`/`batch_status_text`/`batch_stats`；`rules.py` QDII P2 计划字段；`report.py §2/§4` 批次行；`app.py`「批次跟踪」折叠区（标记已执行/取消/新增）；旧库自动建表 |
| R-73 | 卫星轮动参考（独立 P7 分支：小仓位/强规则/慢频率，月度调仓） | [x] | `rules_config.py::SATELLITE_ROTATION/SATELLITE_POOL`、`satellite.py::evaluate`、`pipeline.py`（候选轻量取数 + 结果存 config）、`report.py §7`、`app.py`「卫星轮动」折叠区、`storage.py`（`pool_type` 字段与种子）；卫星总仓 ≤15%、单行业 ≤5%，入场≥2条（估值+成交额+趋势确认），出场估值>70%/跌破MA20或20日涨幅≤-5%/浮盈>20%止盈半仓；P7 不混入 §4 |

---

## 3. 规则配置字典（`etf_monitor/rules_config.py`）

### 3.1 估值状态（`config.py` + `rules.py::classify`）

- 宽基/行业：PE 分位 <30% 低估 / 30–70% 合理 / 70–90% 偏高 / >90% 高估
- 红利类（名称含 红利/央企/股息）：股息率 ≥5% 低估 / 4–5% 合理 / <4% 偏高
- 债券/商品：不套用 PE 分位（短融=现金管理，其余规则待定；有替代锚的按替代锚覆盖）

### 3.2 QDII 溢价分级（`PREMIUM_TIERS`、`QDII_PREMIUM_GRADE`）

| 溢价率 | 分级标签 | 溢价档位 | 优先级 / 行动 |
|---|---|---|---|
| ≥10% | 放弃 | 放弃 | P4 放弃场内买入/等待溢价回落 |
| 8%~10% | 观望 | 观望 | P4 观望/暂停场内买入 |
| 5%~8% | 高溢价警告 | 优选 | P4 暂停场内买入/等待 |
| 2%~5% | 溢价关注 | 优选 | P4 谨慎加仓/等待回落 |
| <2% | 溢价正常 | 优选 | — |

### 3.3 QDII 增持闸门（`QDII_BUY_GATE`）

- `allow_max=3.0`：溢价 >3% 不买入（159513 走 P4 暂停买入；QDII 低配也不补仓）
- `ideal_min/ideal_max=1.0/2.0`：理想买入区
- `batches=3`、`batch_ratio=0.34`：分批买入，单批 ≤ 计划金额 1/3，不足 1 手本次不买

### 3.4 再平衡（`REBALANCE`）

- `deviation_pp=5.0`：单一资产偏离目标权重 >5pp 触发 P2 补仓 / P3 减仓
- `quarter_months=(3, 6, 9, 12)`：季末月为季度再平衡检查窗口（组合体检告警、P2/P3 理由、日报标注）

### 3.5 ETF 质量门槛（`QUALITY_RULES`）

| 指标 | 通过 | 注意 | 不达标 |
|---|---|---|---|
| 规模（亿元，份额×净值，季度披露） | ≥10（≥100 旗舰） | 2~10 正常 | <2 偏小 |
| 20日均成交额（亿元） | ≥1 充足 | 0.2~1 一般 | <0.2 偏低 |
| 年化跟踪误差（%） | ≤0.2 优秀 | 0.2~0.5 合格 | >0.5 较差 |

总评：任一不达标 → 不达标；否则任一注意 → 合格；否则有缺失 → 部分缺失；全通过 → 优质；全缺 → 数据缺失。
跟踪误差口径：基金日增长率（东财净值历史，含分红调整）vs 跟踪指数日收益，std×√252，近 250 日（对齐前先 `sort_index`）；代理指数（561380/399006）不计 TE。
口径标注：`index_type="price"`（本地只能取价格指数，不含股息再投资，TE 系统性偏高），评估时阈值按 `TE_PRICE_RELAX=1.5` 放宽并在质量备注与报告 §5 显式标注，避免误判降级。

### 3.6 市场状态（`MARKET_STATE`，三势战法 · 多指数加权）

- 数据：默认 `sh000001 / sh000300 / sz399006` 加权（权重 0.45/0.30/0.25，在可得指数间归一化；缺失指数不推断并在报告中列明）
- 口径：`30日涨幅=(今收/30日前收−1)×100`，`30日振幅=(近30日最高−近30日最低)/30日前收×100`，`60日跌幅=(今收/60日前收−1)×100`，均为加权值
- 规则：`60日跌幅 ≤ −8%` → **下跌趋势** → 防御/红利/现金；`30日涨幅 ≥ 10%` → **上涨趋势** → 大小盘轮动/跨境增强（仅作提示）；`30日振幅 ≤ 15%` → **震荡趋势** → 量化定投+网格；都不满足 → 状态未明确
- 判定优先级：`down > up > range`；**下跌优先需确认**：下跌指数权重占比 ≥50%，或连续 2 个刷新日命中（首个命中日记「状态未明确」，不切换防御）
- 仅作配置提示，不构成买卖指令

### 3.7 RSI6（`RSI`）

- 周期 `period=6`（通达信 SMA 口径），`warn=80` 标黄，`alert=90` 标红；仅辅助止盈提示，不生成卖出信号

### 3.8 网格（`GRID`）

- `base_price=None`、`range_pct=20`（基准价 ±20%）、`levels=10`（10 份/格）、`min_lot=100`、`lock_base=True`
- **基准价固化**：首次启用写入 `grid_base_price:<code>` / `grid_base_date:<code>`，之后不随行情刷新漂移（否则基准跟着价格走，无法执行跌买涨卖）；页面提供「重置网格基准（按最新价重设）」显式操作；表格输出「基准设定日 / 锁定」
- 已成交档位跳过：`build_grid(..., filled={code: [档位序号]})` 时不重复提示同一格
- 单只覆盖：配置表 `grid_up_pct` / `grid_down_pct`（>0 生效，否则继承全局；创业板/科创可设 8%，红利/500 可设 5%）
- 高单价排除：`max_price=10`（单价 >10 元、一手 >1 万默认不参与网格，报告 §6 单独标注；手工填覆盖时 levels 降到 3 并标注「每格金额过大，仅参考」）
- 每份份数 = 持仓份数 ÷ 10 向下取整到 100 份（最低 100 份）；输出基准价、上下沿、上沿%/下沿%、每格步长%、当前档位、下一买入/卖出价、每份份数/金额；仅参考价位

### 3.9 止损（`STOP_LOSS`，双条件）

- 触发 P0 清仓需**同时**满足：`loss_pct=-20.0`（浮动盈亏 ≤ −20%）且 `weight_max=3.0`（权重 < 3%）**且**（`valuation_high_pct=70`（估值分位 >70%）或 趋势破位：跌破 20 日均线且 `trend_rsi_below=40`（RSI6 <40））
- 仅满足前两条 → 降级 **P4「暂停补仓/观察（止损降级）」**，理由写明「估值处于合理/低估区间，不机械止损」，避免底部割肉

### 3.10 分批执行批次跟踪（`execution_batches`）

- 表字段：`id / code / name / action_type / plan_batches / batch_amount / executed_batches / executed_amount / last_exec_date / last_exec_price / remaining_batches / status / note`
- 状态流转：`待执行` →（标记执行）→ `进行中` →（executed=plan）→ `已完成`；`已取消` 终止
- 写入规则：`pipeline.run_refresh` 落库信号后调用 `storage.sync_batches`（幂等，按 code+action_type 去重）：
  - QDII 分批买入：`plan_batches=3`、`batch_amount=计划金额/3`（单批 ≤1/3，不足 1 手不买）
  - P0 清仓 / P1 合并 / P3 减仓 / P5 止盈：`plan_batches=1` 自动建记录
- 报告：§4 每条建议附「批次：已执行 x/n 批，剩余 y 批（状态）」，无记录显示「待执行」；§2 输出进行中批次数与累计已执行金额
- 页面：`app.py`「批次跟踪（分批执行记录）」折叠区，可标记本批已执行（写入 executed+1、last_exec_date/price、executed_amount，重算 remaining/status）、取消批次、新增手工批次（如自由现金→央企40 换仓）

### 3.11 跟踪差异 / 费率损耗 / 流动性提示 / QDII 净值滞后（补漏细节）

- **跟踪差异**（`metrics.calc_tracking_difference`）：`mean(ETF日收益率 − 指数日收益率) × 250 × 100`（年化日均收益差，%），负值代表跑输指数；与跟踪误差（std 口径）互补，质量评级逻辑不变；代理指数（561380/399006）不计，数据不足标「数据缺失」
- **费率长期损耗**（`FEE_DRAG`、`quality.fee_drag_note`）：`base_fee=0.15%`、`years=10`、`warn_fee=0.50%`；损耗% = `[(1-base/100)^years − (1-fee/100)^years] × 100`；fee ≥0.50% 时诊断表「费率提示」列输出（如 0.60% → 持有10年相对0.15%基准多损耗约4.4%），≤0.25% 不提示；§5 汇总高费率品种
- **流动性拆分提示**（`LIQUIDITY_TIP`、`rules.liquidity_tip`）：20日均成交额 <0.2亿 →「该ETF日均成交额偏低（X.XX亿），建议拆分多日交易」；0.2~0.5亿 →「日均成交额 X.XX亿，建议分2~3日执行」；仅带金额建议的行动清单条目追加，不改变优先级与理由口径
- **QDII 净值滞后备注**：`is_qdii` 且 `nav_date < 行情日` 时，§5 自动追加「QDII净值滞后一个交易日（净值日），溢价率X%基于滞后净值，实际溢价可能偏高/偏低，仅作方向性参考；需结合场内实时买一/卖一判断」，不改变溢价档位与 P4 结论

### 3.12 卫星轮动参考（`SATELLITE_ROTATION`、`satellite.py`，独立 P7）

- 定位：小仓位、强规则、慢频率的卫星子策略（月度调仓），不覆盖核心仓 P0–P6，不引入纯动量追涨
- 候选池 = `satellite_pool` 中未持仓 + 当前持仓中 `pool_type=satellite` 的标的（`pool_type`: core / satellite / cash / excluded）
- 入场：**流动性硬门槛必过**（20日均成交额 ≥0.2亿，不满足直接排除）；**alpha 条件需同时满足**（`entry_min_conditions=2`）：a) PE/PB 历史分位 <30%；b) 近60日相对沪深300超额>0 或 20日涨幅排名前3（二选一）。成交额不再与估值/趋势混算，避免高估值行业 ETF 仅凭流动性+短期动量入场；仅满足 1 条时输出「卫星候选（未通过门槛）」并标注单边信号
- 出场（任一触发）：a) 估值分位 >70% → 止盈；b) 跌破20日均线 或 20日涨幅 ≤-5% → 止损；c) 浮盈 >20% → 止盈半仓（与核心 P5 一致）；单品种浮亏 ≤-8% 也触发止损
- 仓位约束：卫星总仓 ≤15%、单行业 ≤5%；按条件数/20日排名/超额排序分配剩余预算，超限输出「暂缓入场」/「减至上限」，不新增买入；不参与核心仓偏离>5pp 再平衡
- 输出：P7（每只卫星标的最多一条），报告 §7「卫星轮动参考」单列，不混入 §4；诊断表附加标签「卫星池」；卫星池 PE 分位/成交额缺失在 §5 标注「数据缺失，不据此推断」

---

## 4. 诊断表字段字典

| 列名 | 含义 | 来源 / 缺失处理 |
|---|---|---|
| code / name / type / index_code | 代码、名称、类型（核心/卫星/淘汰）、跟踪指数 | instruments + ETF 列表 |
| price / nav / nav_date / shares / cost_price | 最新价、单位净值、净值日期、持仓份数、成本价 | 新浪日线 / 东财列表（净值兜底：旧缓存 → 净值历史） |
| market_value / current_weight / target_weight / deviation | 市值、当前权重%、目标权重%、偏离(pp) | 计算 |
| pe / pe_pct / pe_window / pb / pb_pct / pb_window | PE(TTM)、PE 分位及窗口、PB、PB 分位及窗口 | 中证指数 / 乐咕；缺则空 |
| dividend_yield | 股息率% | 中证指数估值 / 手工「股息率覆盖%」 |
| erp / erp_pct | 股债性价比 1/PE−10Y 国债及分位 | 需 PE 序列 + 国债收益率 |
| max_drawdown_250d | 近 250 日最大回撤% | ETF 日线 |
| rsi6 | RSI6（辅助止盈） | ETF 日线；>80 黄 / >90 红 |
| corr_60d / corr_250d | 与沪深300相关性 | ETF 日线 vs 000300 |
| dup_code / dup_corr | 重复配置对手方与 250 日相关性（>0.9 才判重复配置；60 日 >0.95 仅写备注「观察」） | 持仓两两相关性（`metrics.duplicate_map`） |
| premium_rate / premium_grade | QDII 溢价率%、跨境三档（优选/观望/放弃） | 市价/净值；缺净值→缺失 |
| anchor_name / anchor_value / anchor_judge / anchor_state / anchor_priority / anchor_action / anchor_reason | 替代锚名称/数值/判断/配置状态/触发优先级/行动/理由 | anchors.py；无则空 |
| fund_scale / avg_amount_20d / tracking_error / tracking_difference / quality_grade / quality_note | 规模(亿)、20日均成交额(亿)、年化跟踪误差%、年化跟踪差异%、质量评级、质量备注 | 同花顺份额×净值 / 日线成交额 / 净值增长 vs 指数 |
| fee_rate / fee_tip | 综合费率%（管理费+托管费）、费率长期损耗提示 | 同花顺基金信息；fee≥0.50% 时输出提示 |
| stop_loss / stop_soft | 止损确认（1=浮亏+低权重 且 估值>70% 或 趋势破位 → P0）；止损降级（1=仅浮亏+低权重 → P4 观察） | `rules.stop_verdict` 统一判定 |
| grid_up_pct / grid_down_pct | 网格单只上沿%/下沿%覆盖（空=继承全局 ±20%） | 配置表可选填写 |
| status_tag / tags | 状态标签、附加标签（溢价分级、重复配置） | rules.classify + 替代锚覆盖 |
| data_date / valuation_date / notes | 行情日期、估值日期、备注 | — |
| is_dividend / is_qdii / is_bond / is_commodity | 品类标记（可手工覆盖） | 名称/类型自动推断 |

组合层面（不落单行）：市场状态（存 config `market_state` JSON）、再平衡窗口、网格参考（实时计算）。

---

## 5. 数据源与缓存

| 数据 | 接口 | 缓存名 | 降级 |
|---|---|---|---|
| ETF 列表（名称/市价/净值） | `fund_etf_fund_daily_em` | `etf_list` | 旧缓存；净值缺失→旧缓存→净值历史 |
| ETF 日线 | `fund_etf_hist_sina`（东财兜底） | `etf_hist_{code}` | 旧缓存 → 缺失 |
| ETF 净值历史（跟踪误差） | `fund_etf_fund_info_em` | `nav_hist_{code}`（12h TTL） | 旧缓存 → 缺失 |
| 中证指数历史/估值 | `stock_zh_index_hist_csindex` / `stock_zh_index_value_csindex` | `index_hist_{code}` / `index_value_{code}` | 旧缓存 → 缺失 |
| 乐咕 PE/PB（月度） | 纯 Python token 直连 | `legu_{pe/pb}_{symbol}` | 旧缓存 → 缺失 |
| 国债收益率（中债 10Y/30Y、美债 10Y） | `bond_zh_us_rate` | `bond_yield_v2` | 旧缓存 → 缺失 |
| COMEX 金价 | `futures_foreign_hist("GC")` | `gold_gc` | 旧缓存 → 缺失 |
| 基金份额规模 | `fund_info_ths` | `fund_info_ths_{code}` | 旧缓存 → 缺失 |
| 上证/沪深300/创业板指日线（市场状态） | `stock_zh_index_daily(symbol)` | `sse_index_000001` / `index_daily_sh000300` / `index_daily_sz399006` | 旧缓存 → 缺失（该指数不参与加权，报告中列明） |

所有接口：失败重试 2 次（间隔递增）→ 本地缓存 → 返回 None 并写入页面「数据源告警」。

- **成交量单位**：东财 `成交量` 为「手」（×100 换算）、新浪为「份」，进入 `avg_amount_20d = mean(volume×close)/1e8` 前统一为「份」（`datasource.VOLUME_UNIT`、`metrics.avg_amount_yi`），`tests/test_datasource_units.py` 校验两源量级一致。
- **串行而非并发**：新浪接口内部依赖 `py_mini_racer`(V8)，多线程并发初始化会导致进程崩溃，故 ETF/指数拉取均为串行（牺牲速度换稳定性），代码注释与实现一致。

---

## 6. 已明确不做（范围边界）

- ETF_SKILL 4.2 行业轮动、4.4 杠杆/反向、4.5 套利、5.3 分级基金、7.4 资金流
- 20日涨跌幅排名买卖、行业轮动筛股、前5大重仓股均线
- 不引入付费 API；不引入 tushare 依赖；不自动生成 RSI 卖出指令；网格只给参考价位

---

## 7. 已知限制与待办（Backlog）

- [ ] **辅锚数据源待补**：纳指100 PE-TTM、日经225 远期 P/E、恒指 PE/股息率与风险溢价、PCF 中位数、10Y 实际利率与美元指数（当前均降级为持有/观察）
- [ ] **513920 股息率** 需手工在配置表填「股息率覆盖%」才能启用替代锚规则
- [ ] **规模**为季度披露份额×最新净值，非实时规模；同花顺接口偶发失败（走缓存）
- [ ] **跟踪误差**为近似口径（净值日增长率 vs 指数），与基金公告口径可能有差异
- [x] **分批执行**批次状态跟踪（R-63，`execution_batches` + 页面折叠区）
- [ ] **目标权重未设置时**只能出 P4/P6，无法出 P2/P3 再平衡建议
- [x] 自动化测试入库（R-62，`tests/` 62 用例）
- [x] 最小可行回测框架（`etf_monitor/backtest.py`：walk-forward、T+1 收盘成交、含佣金/滑点；三组策略对比 + CORR_WARN/STOP_LOSS 参数扫描；摘要输出 `data/backtest_report.md`）
- [ ] 回测缺估值分位数据（离线 status_tag 统一按「合理」），rules 策略只验证再平衡/止损/重复配置，估值择时类规则尚无历史验证
- [ ] 北向资金/份额变动等辅助指标未做（属 7.4 资金流，已按要求忽略）

---

## 8. 变更记录

| 日期 | 内容 |
|---|---|
| 2026-12-21 | 初始化 PRD v0.1：单页三栏、13 只标的池、估值/溢价/相关性/回撤诊断、P0–P6 行动清单、SQLite+Parquet 存储、Markdown 日报 |
| 2026-12-21 | 录入持仓快照（14→13 只，恒生科技清仓、自由现金流换入央企40 至 10000 份）；组合体检、盈亏%、股息率覆盖 |
| 2026-12-21 | 替代估值锚模块（8 品种 + 降级逻辑）；规则配置抽取（溢价 2/5/8、再平衡 5pp+季度、质量门槛）；质量三列与跟踪误差口径修正 |
| 2026-12-21 | 启动入口 `启动界面.bat`；QDII 增持闸门（≤3% 买、理想 1–2%、分批 1/3） |
| 2026-12-21 | 项目迁移至 `D:\00_Individual\Streamlint`（校验一致、旧目录删除、无硬编码路径） |
| 2026-12-21 | 市场状态（三势战法·上证指数）；跨境溢价三档（<8 优选/8–10 观望/≥10 放弃）；诊断表 RSI6 列（>80 黄/>90 红）；网格参考模块（±20%、10 份可配置） |
| 2026-12-21 | PRD v0.2 增量：止损并入 P0（亏损>20% 且权重<3%，561380 触发）；P1 重复配置输出「留哪只/清哪只」（权重→估值→费率）；配置表新增网格 per-symbol 覆盖 grid_up_pct/grid_down_pct；诊断表新增「费率%」列 |
| 2026-12-21 | PRD v0.3 增量：目标权重默认种子（首次初始化，现金目标 23%）；P1 保护名单+角色保护+盈利止盈优先（515070→P5 止盈减半，159915 不再清仓）；快照/行情日期口径对账；网格高单价排除（511130/511360）；159915/589000/513920 报告备注 |
| 2026-12-21 | PRD v0.4 增量：R-63 分批执行批次跟踪（`execution_batches` 表、sync_batches 幂等建批次、§2/§4 批次状态、页面「批次跟踪」折叠区标记执行/取消/新增）；R-62 pytest 测试套件入库（`tests/` 25 用例、`requirements-dev.txt`、README 快速开始补 pytest 命令）；P3 目标权重 0% 输出「建议清仓（目标权重 0%）」并提示组合层 P3 优先于对应 §6 买卖点框架的全部买/卖点信号 |
| 2026-12-21 | 补漏细节：tracking_difference 年化日均收益差口径（诊断表「跟踪差异%」+ §5 备注）；费率长期损耗提示（FEE_DRAG，诊断表「费率提示」+ §5 高费率汇总）；流动性差 ETF 拆分多日提示（LIQUIDITY_TIP，行动清单带金额建议追加）；QDII 净值滞后谨慎备注（§5）；测试增至 28 用例 |
| 2026-12-21 | 新增「卫星轮动参考」独立分支（R-73）：`pool_type` 配置字段与种子（515070 satellite / 561380 excluded / 511360 cash）、默认卫星池 10 只行业 ETF；`satellite.py` 输出 P7（入场≥2条、出场估值/均线/浮盈、总仓≤15%、单行业≤5%）；报告 §7 + 页面「卫星轮动」折叠区 + §5 卫星池缺失说明；测试增至 31 用例 |
| 2026-12-25 | 缺陷修复 + 策略纠偏 + 验证补齐（按 `TRAE_IMPLEMENTATION_PROMPT.md` 三阶段）：P0 四项（手工 flag 不再被 `or` 吞掉、锚降级不覆写 `status_tag` 且缺失统计取并集、QDII 溢价缺失禁止买入、替代锚 P3 补金额/份数与现金约束）；口径九项（重复配置改 250 日主判据 + 60 日仅观察、快照日与行情日解耦、TE 价格指数口径与排序、止损双条件降级 P4、网格基准固化可重置、卫星入场改「流动性硬门槛 + 估值&趋势双条件」、黄金锚改历史分位、红利阈值统一 `config.div_thresholds`、市场状态多指数加权 + 下跌连续确认、成交量统一为「份」）；新增 `backtest.py` 回测与参数扫描、`tests/test_pipeline_integration.py`/`test_storage.py`/`test_backtest.py`；测试增至 62 用例 |
