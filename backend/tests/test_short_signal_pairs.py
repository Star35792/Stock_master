"""Only the pre-registered, common cash account paths may enter paired comparisons."""

from decimal import Decimal as D
from itertools import product

import pytest

from scripts.research import (
    short_signal_pairs as pairs,
    short_signal_recheck as recheck,
    short_signal_tables as tables,
)

run = pairs.run


def synthetic():
    rows = {}
    for name, sup, fee, offset in product(run.PRIMARY, (False, True), run.book.FEES, run.OFFSETS):
        good = D(int(name != "B"))
        r = {k: good for k in pairs.MEASURES}
        rows[name, sup, fee, offset] = dict(
            r, name=name, supplemental=sup, fee=fee, offset=offset, overdue=[],
            drawdown=D("-0.20")+good/10,
        )
    return rows


def test_pairing_requires_both_costs_same_offsets_for_each_settlement():
    rows = synthetic()
    rows["L", False, "stress", 3]["blocked"] = "stopped"
    rows["B", False, "base", 6]["blocked"] = "stopped"
    rows["B", True, "base", 9]["blocked"] = "stopped"
    rows["B", True, "F", 12]["blocked"] = "stopped"
    for fee in pairs.COSTS:
        strict = pairs.pair(rows, "L", "B", False, fee)
        assert set(strict["offsets"]) == set(run.OFFSETS)-{3, 6}
        assert pairs.pair(rows, "L", "B", True, fee)["n"] == 19
    assert pairs.pair(rows, "L", "B", False, "F")["n"] == 20
    gate = pairs.gate(rows, "L", "B")
    assert gate["passed"] and set(gate["joint_wins"]) == set(run.OFFSETS)-{3, 6, 9}
    assert pairs.by_fee(rows, "B", True, "base", "F")["n"] == 18
    rows["L", True, "stress", 12]["overdue"].append(("name",))
    assert "overdue" in pairs.gate(rows, "L", "B")["reasons"]


def test_distinct_majorities_cannot_replace_common_winners_or_worst_drawdown():
    rows = synthetic()
    for i in run.OFFSETS[:9]:
        rows["L", True, "stress", i]["sharpe"] = D(0)
    for i in run.OFFSETS[-9:]:
        rows["L", False, "base", i]["total"] = D(-1)
    verdict = pairs.gate(rows, "L", "B")
    assert verdict["joint_wins"] == [27, 30]
    assert verdict["reasons"] == ["intersection"]
    rows["L", True, "base", 30]["drawdown"] = D("-0.21")
    assert "worst" in pairs.gate(rows, "L", "B")["reasons"]
    rows["L", False, "stress", 27]["sharpe"] = None
    assert "undefined_sharpe" in pairs.gate(rows, "L", "B")["reasons"]
    for i in run.OFFSETS[:10]:
        rows["B", False, "stress", i]["blocked"] = "no"
    assert "insufficient" in pairs.gate(rows, "L", "B")["reasons"]


def test_subtract_before_median_and_only_common_complete_interaction():
    rows = synthetic()
    for i, before, after in ((0, 1, 3), (3, 5, 20), (6, 20, 21)):
        rows["L", False, "base", i]["total"] = D(after)
        rows["B", False, "base", i]["total"] = D(before)
    for i in run.OFFSETS[3:]:
        rows["I", False, "stress", i]["blocked"] = "unresolved"
    assert pairs.pair(rows, "L", "B", False, "base", [0, 3, 6])["total"] == 2
    report = pairs.interaction(rows, False, "base")
    assert report["n"] == 3 and report["total"] == -2
    assert pairs.interaction(rows, True, "stress")["n"] == 20
    with pytest.raises(ValueError, match="missing"):
        pairs.table({"accounts": list(rows.values())})


def test_failure_dates_distinguish_late_fill_from_end_of_run_disqualification():
    event = ("s", "2025-01-31", "2025-02-28", "2025-03-03", "month")
    actual = pairs.failure(dict(
        blocked="natural month exceeded", failed_on="2025-04-09", overdue=[event],
        pending=[], open_positions={},
    ))
    assert actual["assessed"] == "2025-04-09" and actual["first_late"] == "2025-03-03"


def test_cost_decomposition_reconciles_to_final_cash():
    row = dict(
        friction="19.60", tax="10", final="50020.40", stock_gross="50", total=".000408",
        fees=dict(impact="15", commission="2", stamp_duty="2.5", transfer_fee="0.10"),
    )
    result = pairs.annotate(row)
    assert result["charges"] == D("29.60") and result["price_pnl"] == 0
    with pytest.raises(ValueError, match="mismatch"):
        pairs.annotate(dict(row, total=".003"))
    with pytest.raises(ValueError, match="mismatch"):
        pairs.annotate(dict(row, friction="18"))


def test_complete_export_separates_effects_absolute_and_original_accounts():
    example = synthetic()
    accounts = []
    for name, sup, fee, offset in product(pairs.TRIALS, (False, True), run.book.FEES, run.OFFSETS):
        row = example["B", sup, fee, offset].copy()
        row.update(name=name, final=D(50000), fees=dict(impact=0, commission=0))
        row["audit"] = dict(rejected_buys=0, rejected_sales=0)
        row.update(days_held=0)
        accounts.append(row)
    section = dict(start="2021-01-01", end="2026-01-01", sessions=1440,
                   calendar_sha256="test", accounts=accounts)
    history = dict(section, accounts=[
        dict(r, name=n, stress=r["fee"] == "stress", interval=60)
        for r in accounts if r["name"] == "B" and r["fee"] != "F" for n in pairs.CONTROL
    ])
    rows = pairs.table(section, history)
    all_records = list(tables.records(section, 0, rows))
    assert len(all_records) == 192 and all(len(x) == len(tables.HEAD) for x in all_records)
    assert all(line[9:11] == (20, 20) for line in all_records)
    with pytest.raises(ValueError, match="unpaired"):
        pairs.table(section, dict(history, calendar_sha256="different"))


def test_continuous_attribution_never_restarts_capital_or_uses_medians_to_add():
    values = [D("50000"), D("50002"), D("50020"), D("50005"), D("50003"), D("49999")]
    assert recheck.signed_blocks(values, 2) == [2, 3, -6]
    with pytest.raises(ValueError, match="boundary"):
        recheck.signed_blocks(values[:-1], 2)
    data = []
    for i in range(20):
        d = D(1000 if i == 0 else 0)
        data.append(dict(
            blocks=[D(2), D(-1), D(-2), d, D(-2), D(1)], sectors={"a": d, "b": D(-2)},
            counts={"a": 1, "b": 2}, exit_gains={"trend": -2, "month": d}, positive=1,
            longest=20, rejects=0,
        ))
    out = recheck.describe(data)
    assert out["mean"] == 48 and out["median_ex4"] == -2 and out["positive_ex4"] == 0
    assert out["largest"] == ("b", 40, -2) and out["winner"] == ("a", 20, 50)
    with pytest.raises(ValueError, match="incomplete"):
        recheck.describe(data[:-1])
