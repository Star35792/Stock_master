"""The fresh-entry rule has one market clock, independent of account resets and fills."""

from datetime import date, timedelta
from decimal import Decimal as D
from itertools import product

import pytest

from scripts.research import liquidity_fresh as trial

panel = trial.run.panel
ACTIVE = panel.Evidence("bank", D(1), D(2), D(1), D(1), D(".5"), D(".25"))


def series(*names):
    days = {}
    for i, symbols in enumerate(names):
        day = date(2021, 1, 18) + timedelta(days=i + 2 * (i // 5))
        queue = tuple(panel.Pick(s, "bank", None, "short") for s in symbols)
        evidence = {s: ACTIVE for s in symbols}
        days[day] = panel.Close(day, queue, evidence, {s: D(1) for s in symbols})
    return days


def picks(row, name):
    return "".join(p.symbol for p in row[name].candidates(name))


def test_lookback_includes_empty_market_days_and_prior_rejected_listings():
    tape = series("A", "", "", "", "", "ABC", "A", "", "", "", "", "A", "A")
    frames, _ = trial.signals(tape)
    ordered = list(frames.values())
    assert all(picks(r, "T") == picks(r, "Q") == picks(r, "L") for r in ordered[:5])
    assert picks(ordered[5], "L") == "ABC"
    assert picks(ordered[5], "T") == "BC" and picks(ordered[5], "Q") == "AB"
    # A remains on the raw list even when T skipped it at the previous close.
    assert picks(ordered[6], "T") == picks(ordered[11], "T") == picks(ordered[12], "T") == ""
    assert all(len(row["T"].queue) == len(row["Q"].queue) for row in ordered)
    for d, row in frames.items():
        assert all(
            x.trend is tape[d].trend and x.evidence is tape[d].evidence for x in row.values()
        )


def test_expiry_and_no_lookahead_across_cash_reset():
    tape = series(*([""] * 239), "A", "AB", "", "", "", "", "A")
    frames, _ = trial.signals(tape)
    assert picks(list(frames.values())[240], "T") == "B"
    assert picks(list(frames.values())[-1], "T") == ""
    later = series(*([""] * 239), "A", "AB", "", "", "", "", "", "A")
    after, _ = trial.signals(later)
    assert picks(list(after.values())[-1], "T") == "A"
    assert list(after.values())[:241] == list(frames.values())[:241]


def test_reject_duplicate_symbol_and_reordered_tape():
    with pytest.raises(ValueError, match="duplicate"):
        trial.signals(series("AA"))
    with pytest.raises(ValueError, match="out-of-order"):
        trial.signals(dict(reversed(series("A", "B").items())))


def synthetic():
    rows = {}
    for n, sup, fee, offset in product(
        trial.NAMES, (False, True), trial.sim.book.FEES, trial.run.OFFSETS
    ):
        value = D(int(n == "T"))
        rows[n, sup, fee, offset] = dict.fromkeys(trial.pairs.MEASURES, value)
    return rows


def test_grade_requires_six_reset_checks_and_real_phase_coverage():
    periods = [synthetic() for _ in range(7)]
    assert trial.outcome(periods, "L")["passed"]
    for offset in trial.run.OFFSETS:
        if offset % 5 in (1, 3):
            periods[0]["T", False, "base", offset]["total"] = D(0)
    result = trial.outcome(periods, "L")
    assert result["gate"]["passed"] and not result["passed"]
    assert result["stability"]["strict"]["positive_phases"] == 3
    periods = [synthetic() for _ in range(7)]
    for rows in periods[1:4]:
        for offset in trial.run.OFFSETS:
            rows["T", True, "base", offset]["total"] = D(0)
    assert not trial.outcome(periods, "Q")["passed"]
    periods[5]["T", True, "stress", 0]["blocked"] = "unliquidated"
    assert "incomplete" in trial.outcome(periods, "Q")["reasons"]


def test_no_impact_and_equal_count_are_separate_controls():
    periods = [synthetic() for _ in range(7)]
    for offset in trial.run.OFFSETS:
        periods[0]["Q", True, "F", offset]["total"] = D(2)
    assert trial.outcome(periods, "L")["passed"]
    assert trial.outcome(periods, "Q")["reasons"] == ["no_impact"]
