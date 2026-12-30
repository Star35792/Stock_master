"""Aligned pivots, matched counts, broker membership and independent raw factor checks."""

from collections import Counter
from datetime import timedelta
from decimal import Decimal as D
from itertools import product

import pytest

from scripts.research import (
    liquidity_boundaries as boundaries,
    liquidity_factor_check as audit,
    liquidity_factors as study,
    liquidity_recheck as replay,
    liquidity_stability as stats,
)
from tests.test_mixed_cash_account import DAYS

ex = study.ex
panel = ex.panel


@pytest.mark.parametrize(("rule", "values", "expected"), [
    ("C", (1, 1, 0, 0), True),
    ("C", (1, 1, 0, 1), False),
    ("C", (1, 1, 0, None), False),
    ("T", (1, 1, 0, -1), False),
    ("T", (2, 1, 0, 1), True),
    ("T", (None, 1, 0, -1), False),
    ("T", (1, None, 0, -1), False),
    ("R", (1, 1, 0, -1), False),
    ("R", (1, 1, 1, 1), True),
    ("R", (1, 1, None, -1), False),
])
def test_fixed_boundaries(rule, values, expected):
    assert study.passes(rule, values) is expected
    if None not in values:
        assert audit.independently_passes(rule, values) is expected
    with pytest.raises(ValueError, match="unregistered"):
        study.passes("CT", values)


def example():
    live = panel.Evidence("bank", D(1), D(2), D(1), D(1), D(), D())
    readings = {
        "a": live._replace(shock=D()), "b": live, "c": live._replace(industry=ex.SECTOR),
        "d": live, "e": live._replace(ratio=D(1)),
    }
    queue = tuple(panel.Pick(k, r.industry, None, "short") for k, r in readings.items())
    full = panel.Close(DAYS[0], queue, readings, {})
    reduced = full._replace(queue=tuple(p for p in queue if p.symbol != "c"))
    rows = [
        (DAYS[0], k, D(10), D(1), D(2 if k in "ace" else 1), D(1),
         D(1 if k in "cd" else -1), D(0 if k in "ade" else 1))
        for k in readings
    ]
    return full, reduced, rows


def test_filtered_groups_use_same_l_pool_not_first_k_of_b_and_no_future_rows():
    full, reduced, rows = example()
    raw = {}
    groups = study.select(full, reduced, rows, raw)
    assert tuple(groups) == study.ANCHORS+study.ARMS
    assert len(study.ARMS) == len(set(study.ARMS)) == 18
    assert len(study.PAIRS) == len(set(study.PAIRS)) == 30
    assert set(study.LABELS) == set(study.ARMS)
    for key, symbols in (
        ("BC", "ade"), ("LC", "d"), ("MC", "b"), ("LR", "cd"), ("MR", "bc"),
        ("LNR", "d"), ("MNR", "b"), ("LT", "c"), ("LNT", ""), ("MNT", ""),
        ("BNT", "ae"), ("B", "abcde"), ("L", "bcd"), ("LN", "bd"),
    ):
        assert "".join(v.symbol for v in groups[key].candidates(key)) == symbols
    for k in study.ARMS:
        assert study.mode(k) == ("B" if k.startswith("B") else "L")
        if study.restricted(k):
            assert all(p.industry != ex.SECTOR for p in groups[k].queue)
    assert list(raw) == [DAYS[0]]
    assert study.select(
        full, reduced, rows+[(DAYS[1], "a", *rows[2][2:])],
    ) == groups
    with pytest.raises(ValueError, match="incomplete"):
        study.select(full, reduced, rows[1:])
    with pytest.raises(ValueError, match="calendars"):
        study.select(full, reduced._replace(day=DAYS[1]), rows)
    with pytest.raises(ValueError, match="as-of"):
        study.select(full, reduced, [(*rows[0][:5], D(2), *rows[0][6:]), *rows[1:]])
    with pytest.raises(ValueError, match="sector"):
        study.select(full, full, rows)


def test_daily_matched_counts_even_when_the_signal_has_no_buyers():
    full, reduced, rows = example()
    raw = {}
    groups = study.select(full, reduced, rows, raw)
    ledger = {}
    for n, f in groups.items():
        for fee in ("F", "base"):
            ledger[n, False, fee, 0] = {
                "trace": {"events": [("screen", f.day, [v.symbol for v in f.queue], {})]},
            }
    counts = audit.audit_queues(ledger, raw)
    assert counts["empty"] == 4
    assert counts["decisions"] == 36
    ledger["MC", False, "F", 0]["trace"]["events"][0][2][0] = "d"
    with pytest.raises(ValueError, match="wrong filter"):
        audit.audit_queues(ledger, raw)



def test_independent_market_windows_ignore_future_volumes_and_ex_rights_price_jump():
    symbol = "600001.SH"
    calendar = [DAYS[0]+timedelta(days=i) for i in range(63)]
    prices = {
        (symbol, day): (D(100 if i < 51 else 50), D(80 if i == 60 else 100))
        for i, day in enumerate(calendar)
    }
    actions = {(symbol, calendar[51]): (0, 1, 0, 0, 0, 0, "bonus_share")}
    expected = D(0), D(0), D(0), D("-0.2")
    assert audit.measures(calendar, 60, prices, actions, symbol) == expected
    prices[symbol, calendar[61]] = D(80), D(20000)
    assert audit.measures(calendar, 60, prices, actions, symbol) == expected
    prices[symbol, calendar[40]] = D(102), D(140)
    v = audit.measures(calendar, 60, prices, actions, symbol)
    assert v[1] < 0 and v[3] == (D(1600)/2040-1).quantize(audit.UNIT)
    with pytest.raises(ValueError, match="insufficient"):
        audit.measures(calendar, 59, prices, actions, symbol)
    actions[symbol, calendar[52]] = (0, 0, 0, 1, 0, 0, "rights_issue")
    with pytest.raises(ValueError, match="corporate action"):
        audit.measures(calendar, 60, prices, actions, symbol)


def test_direct_prices_cover_previous_trend_and_exact_negative_week():
    calendar = [DAYS[0]+timedelta(days=i) for i in range(61)]
    bars = {("s", day): (D(100), D(100)) for day in calendar}
    for i, value in ((40, 105), (55, 112), (60, 108)):
        bars["s", calendar[i]] = D(value), D(100)
    direct = audit.measures(calendar, 60, bars, {}, "s")
    assert direct == (
        D(".08"), (D(108)/105-1).quantize(audit.UNIT),
        (1-D(108)/112).quantize(audit.UNIT), D(0),
    )
    assert all(audit.independently_passes(rule, direct) for rule in study.RULES)


def scenario():
    rows = {}
    for name, sup, fee, offset in product(
        study.ANCHORS+study.ARMS, (False, True), study.sim.book.FEES, study.run.OFFSETS,
    ):
        signal = D(3 if name in study.ARMS and name.startswith("L")
                   else 2 if name.startswith("M") else 1 if name in study.ARMS else 0)
        rows[name, sup, fee, offset] = dict.fromkeys(stats.p.MEASURES, signal) | dict(
            final=50000+signal, gross=10+2*signal, charges=10+signal,
        )
    return rows


def test_joint_criteria_cover_both_universes_three_controls_and_personal_tariffs():
    periods = [scenario() for _ in range(7)]
    assert all(rule["transferable"] for rule in stats.verdict(periods).values())
    result = stats.assess(periods, "", "C")
    assert set(result["checks"]) == {"L", "MC", "BC"}
    impact = result["cases"]["strict"]["attribution"]
    assert impact["selection"] == 1 and impact["count_and_timing"] == 2
    assert impact["gross"] == 6 and impact["savings"] == -3 and impact["total"] == 3
    for i in stats.offsets:
        periods[0]["LNC", True, "F", i]["total"] = D(-1)
    assert not stats.verdict(periods)["C"]["transferable"]
    assert stats.assess(periods, "", "C")["passed"]
    assert not stats.assess(periods, "N", "C")["passed"]
    periods[0]["LC", False, "base", 0]["gross"] = D(0)
    with pytest.raises(ValueError, match="reconcile"):
        stats.assess(periods, "", "C")


def test_good_full_period_cannot_rescue_three_positive_windows_or_phases():
    periods = [scenario() for _ in range(7)]
    assert len(stats.PHASES) == 5 and all(len(phase) == 4 for phase in stats.PHASES)
    for window in periods[1:4]:
        for i in stats.offsets:
            window["LT", False, "base", i]["total"] = D(-1)
    for i in (*stats.PHASES[0], *stats.PHASES[1]):
        periods[0]["LR", False, "base", i]["total"] = D(-1)
    for signal, metric in (("T", "positive_windows"), ("R", "positive_phases")):
        result = stats.assess(periods, "", signal)
        assert result["checks"]["L"]["passed"]
        assert not result["passed"] and result["cases"]["strict"]["base"][metric] == 3
    with pytest.raises(ValueError, match="missing windows"):
        stats.assess(periods[:-1], "", "C")


def test_full_replay_recovers_first_study_queues_and_exact_breadth():
    full, reduced, rows = example()
    frames = study.select(full, reduced, rows)
    data = {k: "proof" for k in ("signals", "census", "industry", "universe", "calendar")}
    d = full.day
    tape, proof, bridge, issuer = replay.sectors_only(({d: frames}, data, "b", "i"))
    expected = ex.select(full, reduced, rows)
    assert tape == {d: expected}
    assert (bridge, issuer) == ("b", "i")
    assert proof["breadth"] == ex.breadth(expected, tuple(expected))
    assert proof["queues"] == ex.digest([(d, {k: f.queue for k, f in expected.items()})])


def test_raw_drift_is_distinct_from_signal_membership_and_exit_signs():
    full, reduced, rows = example()
    pools = {"all": (full,), "ex": (reduced,)}
    first = boundaries.decisions(pools, rows)
    changes = list(rows)
    changes[0] = (*rows[0][:4], D(2)+audit.UNIT, *rows[0][5:])
    assert boundaries.decisions(pools, changes) == first
    counts, maxima, examples = Counter(), Counter(), []
    boundaries.drift([(*v, 1, 1, True) for v in rows],
                     [(*v, 1, 1, True) for v in changes], counts, maxima, examples)
    assert counts == {"rows": 1, "m60": 1} and maxima == {"m60": audit.UNIT}
    changes[0] = (*rows[0][:4], D(1), *rows[0][5:])
    assert boundaries.decisions(pools, changes) != first
    a = {"all": (full._replace(trend={"a": D(0)}),), "ex": (reduced,)}
    b = {"all": (full._replace(trend={"a": audit.UNIT}),), "ex": (reduced,)}
    assert boundaries.decisions(a, rows)[1] != boundaries.decisions(b, rows)[1]
