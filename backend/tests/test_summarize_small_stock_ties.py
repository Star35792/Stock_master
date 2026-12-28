from copy import deepcopy
from decimal import Decimal as D
from statistics import median

import pytest

from scripts.research import summarize_small_stock_ties as f


def synthetic():
    reports = []
    for j, group in enumerate(f.GROUPS):
        report = dict(
            reference_sha256=f.study.market.ARCHIVE, budget="0.50", registered=[[0, 1], [2, 3]],
            order=f.study.ORDER, phases=[], calendar="x", months=["last"],
        )
        if j >= 2:
            report["part"] = j-2
        row = dict(
            trades=2, decisions=110, boundaries=[dict(day="last", equity="52000", trades=2)],
            costs=dict(commission="10", stamp_duty="4", transfer_fee="1", exchange_fee="0",
                       fees="15", slippage_cost="5", friction="20"),
            total="0.04", final="52000", drawdown="-0.08", exposure="0.36", turnover="1.1",
            same_trades_before_friction="0.0404",
        )
        for i in range(20):
            report["phases"].append(dict(
                offset=i, decisions=110, first=i,
                accounts={m: {n: deepcopy(row) for n in group} for m in f.MODES},
            ))
        reports.append(report)
    return reports


def test_same_offsets_across_all_books_and_cost_pressures():
    data = synthetic()
    data[-1]["phases"][7]["accounts"]["stress"]["s3r"] = {"blocked": "missing quote"}
    data[0]["phases"][2]["accounts"]["base"][f.BASE] = {"blocked": "unsettled"}
    p = f.aggregate(data)["scenarios"]
    common = [i for i in range(20) if i not in (2, 7)]
    assert p["base"]["offsets"] == common == p["stress"]["offsets"]
    assert p["base"]["paired"]["s3r"]["count"] == 19
    assert p["stress"]["paired"]["s0r"]["count"] == 20
    assert p["decline_floor"]["common"]["s3r"]["count"] == 20
    assert p["stress"]["blocked"]["s3r"] == {"missing quote": 1}
    for phase in data[-1]["phases"]:
        phase["accounts"]["base"]["s3r"] = {"blocked": "missing quote"}
    p = f.aggregate(data)["scenarios"]
    assert not p["base"]["offsets"]
    assert p["base"]["common"]["buffer"] is None
    assert p["stress"]["common"][f.BASE] is None


def test_direction_and_same_trade_cost_reversal():
    page = synthetic()[0]["phases"][0]["accounts"]["base"]
    rows = []
    for b, v, dd in [("0.09", "0.13", "-0.12"), ("0.04", "0.05", "-0.04"),
                     ("0.04", "0.04", "-0.04")]:
        first = {**page[f.BASE], "total": b}
        second = {**first, "total": v, "drawdown": dd, "costs": {"friction": "15"}}
        rows.append({f.BASE: first, "buffer": second})
    p = f.paired(rows, "buffer")
    assert (p["higher"], p["shallower"], p["both"]) == (2, 2, 1)
    assert p["net"] == D(".01") and p["smaller_loss"] == D(".04")
    assert p["gross_delta"] == D(".0099")
    assert p["costs"] == 15
    assert median([f.gross(x["buffer"]) for x in rows]) == D(".0503")


@pytest.mark.parametrize("case", [
    "seed", "part", "clock", "cost", "absent", "double", "gross", "date", "fees", "count",
])
def test_reject_changed_rows(case):
    reports = synthetic()
    report = reports[-1]
    p = report["phases"][-1]
    accounts = p["accounts"]["stress"]
    x = accounts["s3r"]
    if case == "seed":
        report["registered"][0][0] = 5
    if case == "part":
        report["part"] = 0
    if case == "clock":
        p["first"] = 3
    if case == "cost":
        x["costs"]["commission"] = "2"
    if case == "absent":
        del accounts["s2r"]
    if case == "double":
        x["blocked"] = "missing"
    if case == "gross":
        x["same_trades_before_friction"] = "0.04"
    if case == "date":
        x["boundaries"][0]["day"] = "wrong"
    if case == "fees":
        x["costs"]["slippage_cost"] = "0"
    if case == "count":
        x["decisions"] -= 1
    with pytest.raises(ValueError):
        f.verify(reports)
