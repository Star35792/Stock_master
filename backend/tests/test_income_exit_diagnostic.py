"""Exercise fees, matched offsets, complete windows and the paired original projection."""

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D
from types import MappingProxyType, SimpleNamespace

import pytest

from scripts.ingest.income_reported_pairs import Pair
from scripts.research import (
    disclosed_stock_policy as disclosures,
    income_exit_diagnostic as test,
    income_filings as filings,
    income_reported_exits as restored,
    income_style_review as style,
)

START = date(2024, 3, 23)


def _grid():
    rows = {}
    for label in ("OS", "material"):
        for stress in (False, True):
            for offset in test.STUDY.pairs.OFFSETS:
                row = dict.fromkeys(test.METRICS, D(0))
                row.update(
                    execution_sha256=label,
                    sales=1,
                    missing_prior=0,
                    total=D(".10"),
                    cagr=D(".04"),
                    sharpe=D(".45"),
                    drawdown=D("-.25"),
                )
                if label != "OS":
                    row.update(total=D(".15"), cagr=D(".05"), sharpe=D(".50"), drawdown=D("-.24"))
                rows[label, stress, offset] = row
    return rows


def test_joint_gate_uses_same_households_under_both_costs():
    sample = _grid()
    sample["OS", True, 0] = dict(blocked="unsupported")
    sample["material", False, 3]["sharpe"] = None
    first = test.compare(sample, "material", "OS")
    assert first["n"] == 18 and first["passed"] and first["joint"] == list(range(6, 60, 3))
    assert first["layers"][0]["delta"]["total"] == D(".05")
    sample["material", True, 6]["drawdown"] = D("-.251")
    assert not test.compare(sample, "material", "OS")["passed"]
    sample["material", True, 6]["drawdown"] = D("-.249")
    for offset in range(6, 30, 3):
        sample["material", True, offset]["sharpe"] = D(".45")
    assert not test.compare(sample, "material", "OS")["passed"]
    sample["material", True, 6]["sharpe"] = D(".451")
    assert test.compare(sample, "material", "OS")["passed"]
    sample["material", True, 57] = dict(blocked="unsupported")
    assert not test.compare(sample, "material", "OS")["passed"]


def test_zero_paired_median_does_not_hide_the_changed_group():
    rows = _grid()
    for fee in (False, True):
        for i in range(0, 33, 3):
            rows["material", fee, i] = rows["OS", fee, i]
    result = test.compare(rows, "material", "OS")
    assert not result["passed"]
    for level in result["layers"]:
        assert level["delta"]["total"] == 0
        assert level["increased"] == 9 and level["changed_delta"]["total"] == D(".05")
    for i in range(0, 60, 3):
        rows["OS", True, i] = dict(blocked="unsupported")
    assert test.compare(rows, "material", "OS") == dict(n=0, joint=[], passed=False, layers=[])


def test_two_references_must_pass_the_same_four_resets_and_continuous_sample():
    def checks(yes):
        return [{"passed": k in yes} for k in range(7)]

    pairs = {"X-OS": checks({0, 1, 2, 3, 4}), "X-H": checks({0, 3, 4, 5, 6})}
    assert not test._joint_passed(pairs, "X")
    pairs["X-H"] = checks({0, 1, 2, 3, 4, 6})
    assert test._joint_passed(pairs, "X")
    pairs["X-OS"][0]["passed"] = False
    assert not test._joint_passed(pairs, "X")


def _new(cash=D(80), usable=True):
    symbol = "601088.SH"
    original = disclosures.Observation(
        symbol, 2023, START, 30727, "d" * 64, D(200) if usable else None, D(60), D(53), cash
    )
    pair = Pair(
        symbol,
        2023,
        START,
        30727,
        "d" * 64,
        D(60),
        D(70),
        cash,
        D(90),
        "2026-12-26T00:00:00Z",
        "file",
        1,
        "e" * 64,
        (3, 4),
        (3,),
        "restated",
    )
    days = (START, START + timedelta(days=2), START + timedelta(days=3))
    previous, menus = {}, {}
    for i, day in enumerate(days):
        view = {symbol: original} if i == 1 else {}
        previous[day] = SimpleNamespace(day=day, reports=view)
        menus[day] = filings.Menu(day, (), {"income": ()}, None, MappingProxyType({}))
    return previous, menus, {(symbol, 2023): pair}


def test_only_on_original_visibility_dates_and_unchanged_selection():
    panel, joint, pairs = _new()
    projected, notes = restored.project(joint, panel, pairs)
    assert not any(m.filings for m in joint.values())
    assert [bool(m.filings) for m in projected.values()] == [False, True, False]
    assert all(projected[d].close is joint[d].close for d in joint)
    assert projected[START + timedelta(days=2)].filings["601088.SH"].confirmed
    assert sum(v["eligible"] for v in notes) == 1 and len(notes) == 8
    assert sum(v["gap"] == "no_usable_original" for v in notes) == 7


@pytest.mark.parametrize(
    "change",
    [
        {"year": 2022},
        {"batch_id": 2},
        {"symbol": "600028.SH"},
        {"day": START - timedelta(days=1)},
        {"sha256": "e" * 64},
        {"profit": D(4)},
        {"cash": D(43)},
    ],
)
def test_never_admit_a_different_issue_or_current_figure(change):
    panel, joint, pairs = _new()
    key = next(iter(pairs))
    pairs[key] = replace(pairs[key], **change)
    with pytest.raises(ValueError, match="comparison source"):
        restored.project(joint, panel, pairs)


def test_loss_or_unavailable_comparison_is_a_gap_but_corruption_stops():
    panel, joint, pairs = _new(cash=D(0))
    projected, items = restored.project(joint, panel, pairs)
    assert not any(m.filings for m in projected.values())
    assert sum(q["gap"] == "nonpositive_comparison" for q in items) == 1
    with pytest.raises(ValueError, match="incomplete comparison"):
        restored.project(joint, panel, {})
    panel, joint, _ = _new(usable=False)
    assert all(not r["eligible"] for r in restored.project(joint, panel, {})[1])


def test_exposure_uses_previous_close_only_and_preserves_zero_yield_cash():
    market = [D(".10"), D("-.1"), D(".5")]
    equity = [D(100)] * 4
    stock = [D(0), D(50), D(100), D(55)]
    assert style._matched(market, equity, stock) == [100, 100, 95, D("142.5")]
    assert style._matched(market, equity, [D(0)] * 4) == equity
    with pytest.raises(ValueError, match="prior stock"):
        style._matched(market, equity, [D(-1), *stock[1:]])
    with pytest.raises(ValueError, match="unaligned"):
        style._matched(market[1:], equity, stock)


def test_common_days_correlation_and_nontrading_reconciliation():
    dates = [START + timedelta(days=t) for t in range(4)]
    x = [D(x) for x in (0, 2, -1)]
    assert style._fit(style._centered([v * 2 for v in x]), style._centered(x)) == (2, 1)
    with pytest.raises(ValueError, match="variation"):
        style._fit(style._centered(x), style._centered([D()] * 3))
    b = dict(
        equity=[D(x) for x in (100, 108, 106, 122)],
        stocks=[D(x) for x in (0, 57, 55, 69)],
        fills=[(dates[0], dates[1])],
    )
    assert style._overlap([b, b, b], 1)["n"] == 3
    result = style._retained(dates, [b, b], 1)
    assert result["average_nonstock"] == 2 and result["average_gain"] == 14
    assert result["average_mark_change"] == 12
    with pytest.raises(ValueError, match="non-passive"):
        style._retained(dates, [b], 0)
