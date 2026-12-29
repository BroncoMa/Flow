"""网格参考测试：高单价排除、单只覆盖、基准价固化与重置。"""

from __future__ import annotations

import pandas as pd

from etf_monitor import grid as G


def _diag() -> pd.DataFrame:
    return pd.DataFrame([
        {"code": "511130", "name": "30年国债ETF博时", "price": 113.363, "shares": 200},
        {"code": "511360", "name": "短融ETF海富通", "price": 114.298, "shares": 200},
        {"code": "510300", "name": "沪深300ETF华泰", "price": 4.078, "shares": 3800},
        {"code": "159915", "name": "创业板ETF易方达", "price": 2.352, "shares": 3300,
         "grid_up_pct": 8, "grid_down_pct": 8},
    ])


def test_grid_exclude(tmp_db):
    """单价>10 元的 511130/511360 不出现在网格表，并列入排除说明。"""
    d = _diag()
    g = G.build_grid(d)
    assert "511130" not in set(g["代码"])
    assert "511360" not in set(g["代码"])
    ex = G.high_price_excluded(d)
    assert {e["code"] for e in ex} == {"511130", "511360"}
    assert all(e["lot_amount"] > 10000 for e in ex)
    # 其余 ETF 维持 ±20%/10 份
    row = g[g["代码"] == "510300"].iloc[0]
    assert row["上沿%"] == 20.0 and row["下沿%"] == 20.0
    assert row["当前档位"].endswith("/10")


def test_grid_override_and_high_price_override(tmp_db):
    """单只覆盖生效（创业板 8%）；高单价手填覆盖时保留但 levels=3 并标注仅参考。"""
    g = G.build_grid(_diag())
    r = g[g["代码"] == "159915"].iloc[0]
    assert r["上沿%"] == 8.0 and r["下沿%"] == 8.0
    assert abs(float(r["上沿"]) - round(2.352 * 1.08, 3)) < 0.01
    assert abs(float(r["下沿"]) - round(2.352 * 0.92, 3)) < 0.01

    d2 = pd.DataFrame([{
        "code": "511130", "name": "30年国债ETF博时", "price": 113.363, "shares": 200,
        "grid_up_pct": 8, "grid_down_pct": 8,
    }])
    g2 = G.build_grid(d2)
    assert len(g2) == 1
    assert g2.iloc[0]["当前档位"].endswith("/3")
    assert "仅参考" in str(g2.iloc[0]["说明"])
    assert G.high_price_excluded(d2) == []


def test_grid_base_price_locked(tmp_db):
    """基准价固化：行情价变化后档位不变；显式重置后才更新。"""
    d1 = pd.DataFrame([{"code": "510300", "name": "沪深300ETF华泰", "price": 4.078, "shares": 3800}])
    g1 = G.build_grid(d1)
    base1 = float(g1.iloc[0]["基准价"])
    up1 = float(g1.iloc[0]["上沿"])
    assert g1.iloc[0]["锁定"] == "否"
    assert g1.iloc[0]["基准设定日"] != "—"

    d2 = d1.copy()
    d2.loc[0, "price"] = 4.5
    g2 = G.build_grid(d2)
    assert float(g2.iloc[0]["基准价"]) == base1          # 基准不随最新价漂移
    assert float(g2.iloc[0]["上沿"]) == up1
    assert g2.iloc[0]["锁定"] == "是"

    # 显式重置：基准更新为最新价
    bases = G.resolve_base_prices(d2, reset=True)
    g3 = G.build_grid(d2, bases=bases)
    assert abs(float(g3.iloc[0]["基准价"]) - 4.5) < 1e-9
    assert g3.iloc[0]["锁定"] == "否"


def test_grid_filled_levels_skip(tmp_db):
    """已成交档位跳过：下一买入价不重复提示同一格。"""
    d0 = pd.DataFrame([{"code": "510300", "name": "沪深300ETF华泰", "price": 4.0, "shares": 3800}])
    G.build_grid(d0)  # 固化基准 4.00
    d = pd.DataFrame([{"code": "510300", "name": "沪深300ETF华泰", "price": 3.97, "shares": 3800}])
    row = G.build_grid(d).iloc[0]
    low, up = float(row["下沿"]), float(row["上沿"])
    step = (up - low) / 10.0
    k = int((3.97 - low) // step)
    g1 = G.build_grid(d, filled={"510300": [k]})
    assert float(g1.iloc[0]["下一买入价"]) < float(row["下一买入价"])
