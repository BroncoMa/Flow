"""网格参考测试：高单价排除、单只覆盖与仅参考标注。"""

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


def test_grid_exclude():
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


def test_grid_override_and_high_price_override():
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
