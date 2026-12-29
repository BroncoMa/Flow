"""最小可行回测框架（walk-forward，复用本地 Parquet 缓存，不联网）。

口径与约束：
- 信号只用 T 日及之前的数据；成交价用 T+1 收盘价（禁止前视偏差）。
- 计入双边佣金（默认万分之 2.5，可配置）与滑点（默认万分之 1）。
- 三组策略对比：rules（复用 rules.build_signals 的 P0–P6 逻辑）/
  target_buy_hold（目标权重买入持有，按月回归）/ stock_bond（510500 + 511360 固定比例）。
- 缓存日期不足时明确报出可用区间，不静默截断。
- 离线回测没有估值分位数据，诊断行的 status_tag 统一按「合理」处理（不推断贵贱），
  因此 rules 策略实际验证的是「权重偏离再平衡 + 止损 + 重复配置」三类规则，不含估值择时。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

import pandas as pd

from . import config as C
from . import metrics as M
from . import rules as R
from . import rules_config as RC
from . import storage as S

DEFAULT_COMMISSION = 0.00025   # 双边佣金，万分之 2.5
DEFAULT_SLIPPAGE = 0.0001      # 单边滑点，万分之 1


# ---------------------------------------------------------------------------
# 数据
# ---------------------------------------------------------------------------
def load_price_panel(codes: list[str] | None = None) -> tuple[pd.DataFrame, list[str]]:
    """从本地 Parquet 缓存读取收盘价面板（index=date，columns=code）。

    返回 (panel, 缺失代码列表)。面板按日期升序，缺失代码不填充（不推断）。
    """
    codes = [str(c).zfill(6) for c in (codes or list(RC.TARGET_WEIGHTS_SEED.keys()))]
    series: dict[str, pd.Series] = {}
    missing: list[str] = []
    for code in codes:
        df = S.read_cache(f"etf_hist_{code}")
        if df is None or df.empty or "close" not in df.columns:
            missing.append(code)
            continue
        s = pd.Series(
            pd.to_numeric(df["close"], errors="coerce").values,
            index=pd.to_datetime(df["date"]),
            name=code,
        ).dropna().sort_index()
        s = s[~s.index.duplicated(keep="last")]
        if s.empty:
            missing.append(code)
            continue
        series[code] = s
    if not series:
        return pd.DataFrame(), missing
    panel = pd.concat(series.values(), axis=1).sort_index()
    panel.columns = list(series.keys())
    return panel, missing


def _month_end_dates(index: pd.DatetimeIndex) -> list[pd.Timestamp]:
    """每月最后一个交易日（信号日）。"""
    if len(index) == 0:
        return []
    s = pd.Series(index, index=index)
    return [pd.Timestamp(v) for v in s.groupby([index.year, index.month]).last().tolist()]


# ---------------------------------------------------------------------------
# 策略信号（离线，复用 rules.build_signals）
# ---------------------------------------------------------------------------
def _px_row(row: pd.Series, code: str) -> float | None:
    """取某一行的收盘价；缺失/非正数返回 None（不按 0 处理，避免污染净值）。"""
    v = row.get(code)
    if v is None or pd.isna(v):
        return None
    try:
        v = float(v)
    except Exception:
        return None
    return v if v > 0 else None


def _rules_signals(prices: pd.DataFrame, shares: dict[str, float], cost: dict[str, float],
                   cash: float, target: dict[str, float], corr_warn: float | None = None,
                   loss_pct: float | None = None) -> list[dict]:
    """以 T 日收盘价构造诊断行并复用生产规则引擎，返回行动清单。"""
    last = prices.iloc[-1]
    mv = {c: float(shares.get(c, 0.0)) * (_px_row(last, c) or 0.0) for c in prices.columns}
    total = sum(mv.values()) + cash
    closes = {c: prices[c].dropna() for c in prices.columns}
    dup, _ = M.duplicate_map(closes, corr_warn=corr_warn)
    rows = []
    for c in prices.columns:
        price = _px_row(last, c)
        if price is None:
            continue
        sh = float(shares.get(c, 0.0))
        cur_w = round(mv[c] / total * 100.0, 2) if total > 0 else 0.0
        tgt_w = float(target.get(c, 0.0))
        cp = cost.get(c)
        pnl_pct = round((price / cp - 1.0) * 100.0, 2) if (cp and cp > 0) else None
        row = {
            "code": c, "name": c, "price": price, "shares": sh, "cost_price": cp,
            "market_value": round(mv[c], 2), "current_weight": cur_w, "target_weight": tgt_w,
            "deviation": round(cur_w - tgt_w, 2), "pnl_pct": pnl_pct, "pnl_amount": None,
            "pe_pct": None, "dividend_yield": None, "premium_rate": None,
            "status_tag": "合理", "tags": [], "stop_loss": 0, "stop_soft": 0,
            "dup_code": dup.get(c, (None, None))[0],
            "dup_corr": round(dup[c][1], 3) if c in dup else None,
            "is_qdii": 0, "is_dividend": 0, "is_bond": 0, "is_commodity": 0,
            "type": C.TYPE_CORE, "anchor_name": None, "anchor_priority": None,
            "anchor_action": None, "anchor_reason": None, "avg_amount_20d": None,
        }
        if loss_pct is not None:
            series = closes.get(c)
            above = M.ma_position(series, 20) if series is not None else None
            rsi_v = M.rsi(series, 6) if series is not None else None
            rl, rs = R.stop_verdict(pnl_pct, cur_w, None, above, rsi_v, loss_pct=loss_pct)
            row["stop_loss"], row["stop_soft"] = rl, rs
            row["above_ma20"] = above
            row["rsi6"] = rsi_v
        rows.append(row)
    if not rows:
        return []
    diag = pd.DataFrame(rows)
    has_targets = any(v > 0 for v in target.values())
    # 起始为纯现金时也要允许建仓：有目标权重即视为可出 P2/P3（否则规则组合永远不建仓）
    return R.build_signals(diag, cash, total, any(shares.values()) or has_targets, has_targets,
                           loss_pct=loss_pct, corr_warn=corr_warn)


# ---------------------------------------------------------------------------
# 回测引擎
# ---------------------------------------------------------------------------
@dataclass
class BacktestResult:
    name: str
    curve: pd.Series
    trades: list[dict] = field(default_factory=list)
    metrics: dict = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def _empty_result(name: str, warning: str) -> BacktestResult:
    return BacktestResult(name=name, curve=pd.Series(dtype=float), warnings=[warning])


def _apply_fills(orders: list[dict], fill_prices: pd.Series, cash: float,
                 shares: dict[str, float], cost: dict[str, float],
                 commission: float, slippage: float) -> tuple[float, float]:
    """按次日收盘价撮合成交（买加滑点、卖减滑点），返回 (cash, 成交额)。"""
    traded = 0.0
    for o in orders:
        code = o["code"]
        px = _px_row(fill_prices, code)
        if px is None:
            continue
        side = o["side"]
        qty = float(o.get("shares") or 0.0)
        if qty <= 0:
            continue
        if side == "buy":
            exec_px = px * (1.0 + slippage)
            cost_amt = qty * exec_px
            fee = cost_amt * commission
            if cost_amt + fee > cash:
                # 现金不足：按可用现金缩量（取整到 100 份）
                afford = max(cash, 0.0) / (exec_px * (1.0 + commission))
                qty = int(afford // 100 * 100)
                if qty <= 0:
                    continue
                cost_amt = qty * exec_px
                fee = cost_amt * commission
            prev_sh = shares.get(code, 0.0)
            prev_cost = cost.get(code) or exec_px
            new_sh = prev_sh + qty
            cost[code] = (prev_cost * prev_sh + exec_px * qty) / new_sh if new_sh > 0 else exec_px
            shares[code] = new_sh
            cash -= cost_amt + fee
            traded += cost_amt + fee
        else:
            have = shares.get(code, 0.0)
            qty = min(qty, have)
            if qty <= 0:
                continue
            exec_px = px * (1.0 - slippage)
            gross = qty * exec_px
            fee = gross * commission
            shares[code] = have - qty
            if shares[code] <= 1e-9:
                shares[code] = 0.0
            cash += gross - fee
            traded += gross + fee
    return cash, traded


def _signals_to_orders(signals: list[dict], prices: pd.Series, shares: dict[str, float]) -> list[dict]:
    orders = []
    for s in signals or []:
        pri = s.get("priority")
        act = str(s.get("action") or "")
        code = str(s.get("code") or "")
        px = _px_row(prices, code)
        if px is None:
            continue
        if pri in ("P0", "P1") or "清仓" in act:
            orders.append({"code": code, "side": "sell", "shares": shares.get(code, 0.0)})
        elif pri == "P5":
            qty = s.get("suggested_shares")
            if qty is None:
                qty = shares.get(code, 0.0) / 2.0
            orders.append({"code": code, "side": "sell", "shares": float(qty or 0.0)})
        elif pri == "P3" and ("买入" in act or "加仓" in act):
            amt = s.get("suggested_amount")
            if amt:
                orders.append({"code": code, "side": "buy", "shares": float(amt) / px})
        elif pri == "P3":
            qty = s.get("suggested_shares")
            if qty is None and s.get("suggested_amount"):
                qty = float(s["suggested_amount"]) / px
            orders.append({"code": code, "side": "sell", "shares": float(qty or 0.0)})
        elif pri == "P2":
            amt = s.get("suggested_amount")
            if amt:
                orders.append({"code": code, "side": "buy", "shares": float(amt) / px})
    return orders


def _perf(curve: pd.Series, traded_total: float, avg_equity: float) -> dict:
    c = curve.dropna()
    if len(c) < 2:
        return {"annual_return": None, "sharpe": None, "max_drawdown": None, "turnover": None}
    ret = c.pct_change().dropna()
    years = len(c) / 252.0
    ann = (float(c.iloc[-1]) / float(c.iloc[0])) ** (1.0 / years) - 1.0 if years > 0 else None
    std = ret.std()
    sharpe = float(ret.mean() / std * (252 ** 0.5)) if std and std > 0 else None
    dd = (c / c.cummax() - 1.0).min()
    turnover = (traded_total / avg_equity / years) if (avg_equity and years > 0) else None
    return {
        "annual_return": round(ann * 100.0, 2) if ann is not None else None,
        "sharpe": round(sharpe, 3) if sharpe is not None else None,
        "max_drawdown": round(float(dd) * 100.0, 2),
        "turnover": round(turnover * 100.0, 1) if turnover is not None else None,
    }


def run_backtest(panel: pd.DataFrame, strategy: str = "rules", initial_cash: float = 100000.0,
                 target: dict[str, float] | None = None, commission: float = DEFAULT_COMMISSION,
                 slippage: float = DEFAULT_SLIPPAGE, corr_warn: float | None = None,
                 loss_pct: float | None = None, name: str | None = None) -> BacktestResult:
    """walk-forward 回测：信号日 = 每月最后一个交易日，成交价 = 下一交易日收盘。"""
    name = name or strategy
    if panel is None or panel.empty:
        return _empty_result(name, "价格面板为空（缓存不足），无法回测")
    codes = list(panel.columns)
    if strategy == "stock_bond":
        if "510500" not in codes or "511360" not in codes:
            return _empty_result(name, "缺少 510500 或 511360 缓存，股债基准不可回测")
        target = {"510500": 60.0, "511360": 40.0}
    elif strategy == "target_buy_hold":
        target = dict(target or {k: v for k, v in RC.TARGET_WEIGHTS_SEED.items() if k in codes})
    else:
        target = dict(target or {k: v for k, v in RC.TARGET_WEIGHTS_SEED.items() if k in codes})

    # 优先用「全部标的共同覆盖」的区间，避免早期只有现金导致指标失真；
    # 共同覆盖不足 60 日时退化为 ffill，并在告警里写明（缺失价格不计市值，不按 0 处理）
    common = panel.dropna()
    if len(common) >= 60:
        prices = common
        range_note = "全部标的共同覆盖区间"
    else:
        prices = panel.ffill()
        range_note = "部分标的覆盖不足，按可得数据回测（缺失价格不计市值）"
    index = prices.index
    if len(index) < 60:
        return _empty_result(name, f"可用行情仅 {len(index)} 个交易日（<60），区间不足，不静默截断")

    cash = float(initial_cash)
    shares: dict[str, float] = {c: 0.0 for c in codes}
    cost: dict[str, float] = {}
    trades: list[dict] = []
    curve: list[float] = []
    traded_total = 0.0
    month_ends = set(_month_end_dates(index))

    pending: list[dict] = []
    for i, dt in enumerate(index):
        if pending:
            fill_px = prices.iloc[i]
            cash, traded = _apply_fills(pending, fill_px, cash, shares, cost, commission, slippage)
            traded_total += traded
            for o in pending:
                trades.append({"date": dt.strftime("%Y-%m-%d"), **_serialize(o)})
            pending = []
        equity = cash
        for c in codes:
            px_now = _px_row(prices.iloc[i], c)
            if px_now is not None and shares.get(c):
                equity += shares[c] * px_now
        curve.append(equity)
        if dt in month_ends and i + 1 < len(index):
            hist = prices.iloc[: i + 1]
            if strategy == "rules":
                sigs = _rules_signals(hist, shares, cost, cash, target, corr_warn, loss_pct)
                pending = _signals_to_orders(sigs, prices.iloc[i], shares)
            else:
                total = equity or 1.0
                orders = []
                for c in codes:
                    tgt_w = float(target.get(c, 0.0))
                    px = _px_row(prices.iloc[i], c)
                    if px is None:
                        continue
                    cur_amt = shares.get(c, 0.0) * px
                    want = total * tgt_w / 100.0
                    delta = want - cur_amt
                    if abs(delta) < total * 0.005:
                        continue
                    orders.append({"code": c, "side": "buy" if delta > 0 else "sell",
                                   "shares": abs(delta) / px})
                pending = orders

    curve_s = pd.Series(curve, index=index)
    avg_equity = float(curve_s.mean())
    return BacktestResult(
        name=name, curve=curve_s, trades=trades,
        metrics=_perf(curve_s, traded_total, avg_equity),
        warnings=[f"可用区间（{range_note}）{index.min().date()} ~ {index.max().date()}（{len(index)} 个交易日）"],
    )


def _serialize(o: dict) -> dict:
    out = dict(o)
    out["shares"] = round(float(out.get("shares") or 0.0), 2)
    return out


# ---------------------------------------------------------------------------
# 参数敏感性扫描
# ---------------------------------------------------------------------------
def sensitivity_scan(panel: pd.DataFrame, corr_list: tuple = (0.85, 0.90, 0.95),
                     loss_list: tuple = (-15.0, -20.0, -25.0),
                     base_loss: float = -20.0) -> pd.DataFrame:
    """对 CORR_WARN 与 STOP_LOSS.loss_pct 做网格扫描，输出夏普/回撤/换手对比。

    corr 扫描时止损固定为 base_loss；loss 扫描时相关性固定为当前 CORR_WARN。
    稳定性判断：同一参数维度内夏普极差 <= 0.2 视为稳定（避免围绕少量标的过拟合）。
    """
    rows = []
    for corr in corr_list:
        r = run_backtest(panel, "rules", corr_warn=corr, loss_pct=base_loss,
                         name=f"corr={corr:.2f}")
        rows.append({"参数": f"CORR_WARN={corr:.2f}", "止损%": base_loss, **r.metrics})
    for loss in loss_list:
        r = run_backtest(panel, "rules", corr_warn=C.CORR_WARN, loss_pct=loss,
                         name=f"loss={loss:.0f}")
        rows.append({"参数": f"STOP_LOSS.loss_pct={loss:.0f}", "止损%": loss, **r.metrics})
    df = pd.DataFrame(rows)
    if not df.empty:
        def _spread(vals: list) -> float:
            nums = [v for v in vals if v is not None]
            return (max(nums) - min(nums)) if len(nums) > 1 else 0.0

        sharpe = df["sharpe"].tolist() if "sharpe" in df.columns else []
        spread_corr = _spread(sharpe[:len(corr_list)])
        spread_loss = _spread(sharpe[len(corr_list):])

        def _label(spread: float) -> str:
            if spread == 0.0:
                return "无影响"
            return "稳定" if spread <= 0.2 else "敏感"

        df["稳定性"] = [_label(spread_corr)] * len(corr_list) + [_label(spread_loss)] * len(loss_list)
    return df


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------
def build_summary(results: list[BacktestResult], scan: pd.DataFrame | None = None) -> str:
    lines = ["# 回测摘要（walk-forward · T+1 收盘成交 · 含佣金与滑点）", ""]
    lines.append(f"- 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append(f"- 佣金 {DEFAULT_COMMISSION * 1e4:.1f}bp（双边）/ 滑点 {DEFAULT_SLIPPAGE * 1e4:.1f}bp（单边）")
    lines.append("")
    lines.append("| 策略 | 年化收益% | 夏普 | 最大回撤% | 年化换手% | 区间 |")
    lines.append("|---|---|---|---|---|---|")
    for r in results:
        m = r.metrics
        rng = r.warnings[0] if r.warnings else "—"
        lines.append(
            f"| {r.name} | {_fmt(m.get('annual_return'))} | {_fmt(m.get('sharpe'), 3)} | "
            f"{_fmt(m.get('max_drawdown'))} | {_fmt(m.get('turnover'))} | {rng} |"
        )
    lines.append("")
    if scan is not None and not scan.empty:
        lines.append("## 参数敏感性扫描")
        lines.append("")
        cols = [c for c in ("参数", "止损%", "annual_return", "sharpe", "max_drawdown", "turnover", "稳定性") if c in scan.columns]
        lines.append("| " + " | ".join(cols) + " |")
        lines.append("|" + "|".join(["---"] * len(cols)) + "|")
        for rec in scan.to_dict("records"):
            lines.append("| " + " | ".join(_fmt(rec.get(c), 3) if isinstance(rec.get(c), float) else str(rec.get(c) or "—") for c in cols) + " |")
        lines.append("")
        uniform = True
        if "sharpe" in scan.columns:
            uniform = bool(scan["sharpe"].nunique(dropna=True) <= 1)
        if uniform:
            lines.append("> 说明：本区间内各参数组合结果一致，标注为「无影响」，不代表参数稳健。"
                         "离线回测按目标权重建仓（单只权重 ≥8%），而止损双条件要求「浮亏 ≤ loss_pct 且权重 <3%」，"
                         "该止损路径在本次回测中未被覆盖；相关性维度亦受角色保护/重复配置未触发影响。"
                         "需在含小仓位与真实持仓路径的样本上复核，不能据此认定参数不敏感。")
            lines.append("")
    lines.append("> 离线回测无估值分位数据，诊断行 status_tag 统一按「合理」处理，rules 策略只验证"
                 "权重偏离再平衡 / 止损 / 重复配置三类规则；结果仅作研究参考，不构成投资建议。")
    return "\n".join(lines)


def _fmt(v, nd: int = 2) -> str:
    if v is None:
        return "—"
    try:
        if pd.isna(v):
            return "—"
        return f"{float(v):.{nd}f}"
    except Exception:
        return str(v)


def write_report(path: str | None = None) -> str:
    """跑三组策略 + 参数扫描，写出 Markdown 摘要（默认 data/backtest_report.md）。"""
    panel, missing = load_price_panel()
    path = path or str(C.DATA_DIR / "backtest_report.md")
    if panel.empty:
        text = "# 回测摘要\n\n- 无可用缓存（data/cache/etf_hist_*.parquet），无法回测\n"
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path
    results = [
        run_backtest(panel, "rules", name="当前规则组合"),
        run_backtest(panel, "target_buy_hold", name="目标权重买入持有"),
        run_backtest(panel, "stock_bond", name="股债基准（500+短融）"),
    ]
    if missing:
        results[0].warnings.append(f"缺失缓存代码（未参与）：{','.join(missing)}")
    scan = sensitivity_scan(panel)
    text = build_summary(results, scan)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path
