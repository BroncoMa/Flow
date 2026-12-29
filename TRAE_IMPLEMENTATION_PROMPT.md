# 给 Trae 的实现 Prompt：Streamlint ETF 监控与规则引擎修复升级

> 使用方式：把下方正文整段复制给 Trae；**推荐按 Phase 逐个发送并逐段验收**，不要一次性全量改完。
> 每个 Phase 结束的硬验收：`"/c/Users/machengguang/AppData/Local/Programs/Python/Python310/python.exe" -m pytest tests/ -q` 全部通过，且未破坏 `data/etf_monitor.db` 中的持仓与现金数据。

---

## 0. 角色与项目上下文

你是资深 Python 量化工程师 + ETF 投资规则专家。请对 `D:/00_Individual/Streamlint` 项目做一次**缺陷修复 + 策略纠偏 + 验证补齐**。

**项目定位**：个人 ETF 核心-卫星规则仪表盘。核心模块：

| 文件 | 职责 |
|---|---|
| `etf_monitor/datasource.py` | 行情/估值/溢价数据拉取与缓存降级 |
| `etf_monitor/metrics.py` | 分位、相关性、跟踪误差、RSI、回撤等纯函数 |
| `etf_monitor/anchors.py` | 替代估值锚（QDII 溢价/红利/黄金/30Y 国债/现金） |
| `etf_monitor/grid.py` | 网格价位计算 |
| `etf_monitor/market_state.py` | 市场状态判定 |
| `etf_monitor/rules.py` | P0–P6 行动信号生成（每只标的最多一条） |
| `etf_monitor/rules_config.py` / `config.py` | 阈值与规则配置 |
| `etf_monitor/portfolio.py` | 组合体检汇总 |
| `etf_monitor/pipeline.py` | `run_refresh` 主流程，串起上述模块并落库 |
| `etf_monitor/storage.py` | SQLite + Parquet 缓存读写 |
| `etf_monitor/report.py` / `app.py` | 报告生成与 Streamlit UI |

**基线事实（已实测）**：Python310 下 `31 passed`；生产库 13 instruments / 13 holdings / 13 snapshots(2026-12-18) / 13 signals / 6 batches；Parquet 缓存行情到 2026-12-22，与快照日期脱节。

**硬性约束（务必遵守）**：
1. 不要修改 `data/etf_monitor.db` 中的 `holdings`、`instruments` 用户手工数据，也不要清空 Parquet 缓存。
2. 不新增第三方重型依赖；回测/测试优先复用 `pandas`/`numpy`/`pytest`/现有缓存。
3. 所有由缺失数据导致的判断，统一原则：**不推断、不按 0 处理，显式标"数据缺失"并阻止乐观动作**。
4. 每处修复必须补对应的单元测试（`tests/` 下）；优先补 pipeline 级集成测试，不要只测纯函数。
5. 保持现有 UI 字段与信号 schema 向后兼容；新增字段只允许追加，不删除或改名。
6. 所有中文注释/报告文案保持简洁可追溯；代码使用 ASCII 直引号。

---

## Phase 1：P0 缺陷修复（最高优先级，逐条落地）

### 1.1 手工覆盖 flag 被 `or` 吞掉

- **位置**：`etf_monitor/pipeline.py:289`
- **现状**：`flags = {k: int(meta.get(k) or auto[k]) for k in auto}`
- **根因**：`meta` 中手工填 `0` 时 `0 or auto[k]` 取到自动推断值。实测手工把 `159513` 的 `is_qdii` 置 0，结果仍为 1；4 个 flag（`is_qdii/is_bond/is_commodity/is_dividend`）全受影响。
- **要求**：改为 `auto[k] if meta.get(k) is None else int(meta[k])`，并正确处理空字符串/NaN（视作未设置，回退自动推断）。
- **验收**：新增单测覆盖 `meta = {"is_qdii": 0}`、`{"is_qdii": 1}`、`{"is_qdii": None}`、`{}` 四种输入，断言 0 不被覆盖。

### 1.2 锚降级覆写 `status_tag`，导致数据缺失统计为 0

- **位置**：`etf_monitor/pipeline.py:493-505`、`etf_monitor/portfolio.py:38`、`etf_monitor/portfolio.py:113`
- **现状**：`row["status_tag"] = anchor["anchor_tag"]` 把 `classify()` 给出的 `"数据缺失"` 覆盖成 `"降级"`；而 `portfolio.summarize` 只统计 `status_tag == "数据缺失"`。生产快照实测 `missing_count=0`，实际有 3 只（159866/159920/513920）主锚降级、关键估值缺失。
- **要求**：
  1. 不要再用 `anchor_tag` 覆盖 `status_tag`；`status_tag` 保留 `classify()` 的估值状态语义，锚状态单独由 `anchor_state` 表达（已有该字段）。
  2. `portfolio.summarize` 的 `missing` 统计改为并集：`status_tag == "数据缺失"` 或 `anchor_state == "降级"`（或锚 judge 为"数据缺失"），并输出降级标的清单字段（如 `degraded_codes`）。
  3. `health_alerts` 文案同步更新，区分"关键估值数据缺失"与"主锚降级，使用替代锚"。
  4. 检查 `report.py` / `app.py` 对 `anchor_tag` 的展示依赖，确保 UI 仍能显示"降级"标签（可从 `anchor_state` 派生）。
- **验收**：用生产快照 `S.load_snapshot()` 跑 `P.summarize(...)`，`missing_count >= 3` 且包含 159866/159920/513920；新增单测覆盖 `anchor_state="降级"` 且 `status_tag="合理"` 的行。

### 1.3 QDII 溢价缺失时按 0% 放行补仓

- **位置**：`etf_monitor/rules.py:292`
- **现状**：`if r.get("is_qdii") and (_num(r.get("premium_rate")) or 0.0) > RC.QDII_BUY_GATE["allow_max"]:`
- **根因**：`premium_rate` 为 `None` 时被当成 0%，不触发拦截，实测仍给出 P2 补仓建议。
- **要求**：QDII 标的若 `premium_rate` 缺失，**禁止** P2 补仓与任何买入类动作；在 reason 中写明"QDII 溢价率数据缺失，不推断，暂不给出买入建议"。同时检查 `anchors.py:_eval_qdii_premium` 与 `rules.py:365` 附近是否也有同类 `or 0.0` 默认值，一并修正。
- **验收**：构造 `is_qdii=1, premium_rate=None, deviation=-10` 的 diag，断言不产生 P2 买入信号；`premium_rate=1.5` 仍按闸门正常出信号。

### 1.4 替代锚 P3「分批买入」无金额无份数、不校验现金与目标权重

- **位置**：`etf_monitor/anchors.py:103-137`、`etf_monitor/rules.py:351-365`
- **现状**：`anchors.evaluate("159513", {"premium_rate": 1.5})` 给出 `("P3", "分批买入（每批 ≤ 计划金额 1/3）")`，但 `build_signals` 中 `suggested_amount=None, suggested_shares=None`，且未校验现金余额与目标权重（目标权重 0% 的标的也可能收到买入建议）。
- **要求**：
  1. 在 `build_signals` 替代锚分支中，仅当 `action` 属于买入类时，按与 P2 一致的口径计算计划金额：`计划金额 = min(达标补仓额, 可用现金, 目标权重上限所需金额)`，每批 ≤ 计划金额 / `QDII_BUY_GATE["batches"]`，再按价格折算份数（取整到 100 份）。
  2. 若目标权重为 0 且无持仓，降级为"仅提示（不生成买入金额）"并在 reason 中说明；若可用现金不足，明确提示资金不足。
  3. 保持"每只标的最多一条信号"与 P0–P6 优先级覆盖逻辑不变。
- **验收**：对 `premium_rate=1.5`、`target_weight=10`、`cash=100000` 的 159513，断言 `suggested_amount > 0`、`suggested_shares > 0` 且 `suggested_amount <= 计划金额/3`；对 `target_weight=0` 断言不产生买入金额。

---

## Phase 2：策略与口径纠偏（P1/P2）

### 2.1 重复配置相关性口径

- **位置**：`etf_monitor/pipeline.py:240-242`
- **现状**：`corr = max([c60, c250])`。实测 `510500–515070: c60=0.918 / c250=0.585`、`515070–589000: c60=0.948 / c250=0.615`，短期同涨跌被误判为重复配置。
- **要求**：以 `c250` 作为重复配置主判据（`> CORR_WARN` 才进入 P1 候选），`c60` 仅作为辅助标注写入理由；若需要短周期预警，另设 `CORR_SHORT_WARN` 字段做"观察"提示，不触发清仓。
- **验收**：上述两对标的不再进入 P1 重复配置清单；新增单测覆盖 `c60>0.9, c250<0.9` 与双窗口均 `>0.9` 两种情况。

### 2.2 快照主键与行情日期解耦

- **位置**：`etf_monitor/pipeline.py:524`、`etf_monitor/storage.py`
- **现状**：`snapshot_date = max(r["data_date"])`（取行情日）。行情未更新时重复刷新覆盖同日快照，生产库仅 1 个快照日期，"上周 vs 本周"对比失效。
- **要求**：`snapshot_date` 使用刷新当天日期；`data_date` 单独保存行情最新日期并写入快照表（若 schema 无该列则安全迁移增加列）。`S.save_snapshot` 按 `snapshot_date` 落库，允许同 `data_date`、不同 `snapshot_date` 的多条历史记录；报告中的"对比"逻辑据此取最近两个不同 `snapshot_date`。
- **验收**：连续两次调用 `run_refresh`（相同行情缓存、不同刷新日）产生 2 条 snapshot 记录；`config["snapshot_date"]` 与 `config["market_data_date"]` 语义一致不冲突。

### 2.3 跟踪误差口径偏差

- **位置**：`etf_monitor/metrics.py:114-150`、`etf_monitor/pipeline.py:430-431`
- **现状**：跟踪误差 = `std(ETF 日增长率 − 指数收盘价收益率)`，用价格指数而非全收益指数，系统性高估跟踪误差，易把质量评级压成"不达标"；`concat` 前未强制按 `date` 排序。
- **要求**：
  1. 所有 `pd.concat` 对齐前先 `sort_index()`。
  2. 优先接入全收益指数（若数据源可得）；若只能拿到价格指数，在 `calc_tracking_error` / `calc_tracking_difference` 的返回值或元数据中显式标注口径 `index_type="price"`（不含股息再投资），并在报告/评级阈值处按该口径放宽或跳过质量降级，避免误判。
  3. 补单测验证乱序输入与缺失值处理。
- **验收**：乱序序列结果与排序后一致；报告中能明确看到 TE 口径标注。

### 2.4 止损规则改为双重条件（策略争议，需先确认口径）

- **位置**：`etf_monitor/rules.py:163-188`、`etf_monitor/rules_config.py:193-200`
- **现状**：`浮亏 ≤ -20% 且权重 < 3%` → P0 建议清仓。实测 `561380 电网 ETF -32.6%` 触发，但其 PE 分位 60.3%（"合理"），机械清仓等于底部割肉。
- **要求**：改为双条件组合，避免估值合理时清仓：
  - 触发 P0 清仓需同时满足：`浮亏 ≤ loss_pct` **且** `权重 < weight_max` **且**（`估值分位 > 70%` 或 `质量/趋势不达标`，如 `close < MA20` 且 `RSI < 40`）。
  - 仅满足前两条时，降级为 P4「暂停补仓 / 观察」，reason 中说明"估值处于合理/低估区间，不机械止损"。
  - 阈值集中到 `rules_config.STOP_LOSS`，保留可配置性。
- **验收**：`561380` 场景（PE 分位 60.3%、浮亏 -32.6%、权重 <3%）不再产生 P0 清仓；估值 >70% 且趋势破位时仍产生 P0。

### 2.5 网格基准价固化

- **位置**：`etf_monitor/grid.py:59-80`、`etf_monitor/rules_config.py:180-188`
- **现状**：`base_price=None` → 每次刷新取最新价作基准 ±20%，基准随价格漂移，无法执行"跌买涨卖"。
- **要求**：支持把基准价固化到 `config`（如 `grid_base_price:<code>`，首次启用时写入、之后不随行情刷新自动改动），并提供"重置基准"显式操作；`build_grid` 增加 `locked: bool` 与已成交档位跳过参数，输出每档相对固定基准的涨跌幅与建议份数。UI 显示基准设定日与基准价。
- **验收**：连续两次以不同最新价调用 `build_grid`，档位价格不变；显式重置后基准更新。

### 2.6 卫星入场门槛重构

- **位置**：`etf_monitor/satellite.py`
- **现状**：`估值<30% / 成交额≥0.2亿 / 趋势确认` 三选二。成交额是流动性门槛而非 alpha 信号，与估值、趋势混算会放高高估值行业 ETF 入场。
- **要求**：成交额 ≥ 门槛改为**必过硬门槛**（不满足直接排除），估值与趋势改为**至少各满足 1 条**（或至少满足 1 条并在报告中标注单边风险）。阈值集中到 `rules_config`。
- **验收**：高估值 + 高成交额 + 强趋势的标的不再通过卫星入场；低估值 + 低成交额被流动性门槛拦下。

### 2.7 替代估值锚口径统一

- **位置**：`etf_monitor/anchors.py:55,85,228-264`、`etf_monitor/config.py:104-105`
- **现状**：
  - `518680 金 ETF` 用 COMEX 绝对价位 `3500/4500`（`_eval_gold`）：
    **非平稳序列**，金价中枢上移后会永久停留在"可关注"。
  - 红利锚阈值冲突：`config.DIV_YIELD_LOW=5.0 / HIGH=4.0` vs `anchors.py` 513920 的 `low=4.5, high=5.5`。
- **要求**：
  1. 黄金锚改为**相对口径优先**：历史股息/价格分位或实际利率（规则中已预留 `real_rate`）+ 美元指数；若保留绝对价位仅作辅助参考并标注"绝对价位非平稳，仅供参考"，不得作为主要买卖触发。
  2. 统一红利类股息率阈值，删除重复定义，全部引用 `config.DIV_YIELD_LOW / DIV_YIELD_HIGH`；若 513920（港股通央企红利）确需不同口径，在 config 中显式建立"港股红利专用阈值"并写明理由，不要散落在 anchors.py。
- **验收**：`anchors.py` 中不再有硬编码与 `config.py` 冲突的股息率数值；黄金锚单测覆盖"金价中枢上移但分位仍高"的场景。

### 2.8 市场状态判定扩展

- **位置**：`etf_monitor/market_state.py`、`etf_monitor/rules_config.py:152`
- **现状**：仅用上证指数 30 日涨幅/振幅、60 日跌幅，下跌优先；持仓含创业板/科创/纳指/日经/港股/黄金/30Y 国债，与上证相关性弱，V 型反弹时"下跌优先"误判防御。
- **要求**：引入与持仓匹配的多指数加权（如沪深300 + 创业板指 + 纳指 + 恒生 + 中证全债），按组合实际权重或目标权重加权；"下跌优先"改为需要**连续确认**（如连续 2 个刷新日）或权重占比过半才切换防御，降低单日噪音误判。
- **验收**：单测覆盖"上证跌但成长/海外强"与"连续两日下跌确认"两种场景。

### 2.9 成交额单位核实

- **位置**：`etf_monitor/pipeline.py:128-129,374-375`、`etf_monitor/datasource.py`
- **现状**：`成交额 = volume × close`，新浪与东财兜底源的 `volume` 单位（份 / 手）未统一，混用会差 100 倍。
- **要求**：按数据源显式标注 volume 单位并在进入计算前统一为"份"（东财"手"×100，新浪按实测确认）；补一个单元测试用固定样本验证不同来源算出的 `avg_amount_20d` 量级一致。

---

## Phase 3：验证能力补齐（消除"零回测"缺口）

### 3.1 最小可行回测框架

- **新增**：`etf_monitor/backtest.py` + `tests/test_backtest.py`
- **数据**：复用 `data/` 下 Parquet 缓存，不联网。
- **要求**：实现 walk-forward 回测器，输出年化收益、夏普、最大回撤、换手率、扣费后净值曲线；至少支持三组策略对比：
  1. 当前规则组合（复用 `rules.build_signals` 的信号逻辑，按 T+1 收盘执行，禁止前视偏差）
  2. 目标权重买入持有（`TARGET_WEIGHTS_SEED` + `TARGET_CASH_SEED`）
  3. 股债基准（如 510500 + 511360 固定比例）
- **约束**：信号使用 T 日及之前数据，成交价用 T+1 收盘；计入双边佣金（默认万分之 2.5，可配置）与滑点；缓存日期不足时明确报出可用区间，不静默截断。
- **产出**：一份 Markdown/CSV 回测摘要到 `data/backtest_report.md`（不覆盖已有文件之外的数据）。

### 3.2 参数敏感性扫描

- **要求**：对 `CORR_WARN`（0.85/0.90/0.95）与 `STOP_LOSS["loss_pct"]`（-15/-20/-25）做网格扫描，输出各参数组合的夏普/回撤/换手率对比表，标注是否稳定（避免围绕 13 只标的过拟合）。

### 3.3 测试与工程补齐

1. 补 `tests/test_pipeline_integration.py`：用临时 SQLite + 内存 DataFrame 跑 `run_refresh`，覆盖 Phase 1 全部 4 个 P0 场景与 `flags` 覆盖、缺失值边界。
2. 补 `tests/test_storage.py`：快照多日期主键、缓存降级行为。
3. `datasource.py` 中注释写"并发"但实际串行：要么改为 `ThreadPoolExecutor` 并发拉取（限制 max_workers=4，保留 warnings 顺序稳定），要么修正注释为"串行"，二选一并说明选择理由。
4. 全量 `pytest` 通过后，跑一次 `python app.py` 的 import/启动冒烟检查（不覆盖生产库）。

---

## 最终验收清单

Trae 完成每个 Phase 后请逐项报告结果与改动文件清单：

| # | 检查项 | 期望 |
|---|---|---|
| 1 | `"/c/Users/machengguang/AppData/Local/Programs/Python/Python310/python.exe" -m pytest tests/ -q` | 全部通过，且用例数 > 31 |
| 2 | 生产快照 `missing_count` | ≥ 3（含 159866/159920/513920） |
| 3 | `meta.is_qdii=0` | 实际 flags 中 `is_qdii == 0` |
| 4 | QDII `premium_rate=None` | 不产生 P2 买入信号 |
| 5 | 159513 锚 P3「分批买入」 | `suggested_amount` 与 `suggested_shares` 非空且受现金/批次约束 |
| 6 | 510500–515070 / 515070–589000 | 不再误判为重复配置 |
| 7 | 连续两次刷新（同行情缓存） | 生成 2 条不同 `snapshot_date` 的快照 |
| 8 | 561380 止损场景 | 估值合理时不再 P0 清仓，降级为观察 |
| 9 | 网格基准 | 不同最新价下档位不变 |
| 10 | 回测摘要 | 输出三类策略对比与参数扫描结果 |

**交付说明**：请按 Phase 顺序提交，每个 Phase 给出「改动文件 / 关键逻辑 / 新增测试 / 验证输出」四项摘要；若某项因数据源限制无法实现，明确说明原因和降级方案，不要静默跳过。

---

> 免责声明：本项目规则与回测结果仅作个人研究与决策辅助，不构成投资建议。市场有风险，投资需谨慎。
