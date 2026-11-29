from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from scripts.research.challenge_stock_single_slot_entry import trace_slot
from scripts.research.freeze_stock_condition_candidates import Signals

START = date(2026, 9, 28)
SESSIONS = tuple(START + timedelta(days=i) for i in range(3))


def _seats(*symbols):
    return tuple(
        (rank, Signals(symbol, D(10), D(0), D(0), D(60_000_000), D(10), D(9)))
        for rank, symbol in enumerate(symbols, 3)
    )


def _bar(low: str) -> tuple[D, D, D]:
    return D(10), D(low), D(10)


@pytest.mark.parametrize(("tenure", "equal", "symbols", "statuses"), [
    (1, False, "ABC", ("no_touch", "no_touch", "price_touch")),
    (1, True, "AB", ("no_touch", "price_touch")),
    (2, False, "AA", ("no_touch", "price_touch")),
    (3, True, "AA", ("no_touch", "price_touch")),
])
def test_slot_follows_preassigned_rank_and_stops_at_first_event(tenure, equal, symbols, statuses):
    first, second, third = SESSIONS
    prices = {
        "A": {first: _bar("9.10"), second: _bar("8.90")},
        "B": {first: _bar("8.70"), second: _bar("9.00")},
        "C": {third: _bar("8.99")},
    }
    result = trace_slot(_seats("A", "B", "C"), SESSIONS, prices, {}, {},
                        active_sessions=tenure, allow_equal=equal)

    assert result["status"] == "price_touch"
    assert [(row["symbol"], row["status"]) for row in result["path"]] == list(
        zip(symbols, statuses, strict=True)
    )
    assert result["path"][-1]["original_rank"] == 3 + "ABC".index(symbols[-1])


@pytest.mark.parametrize(("actions", "unverified", "reason"), [
    ({"A": {START}}, {"A": {START}}, "corporate_action"),
    ({}, {"A": {START}}, "unverified_postclose_price"),
    ({}, {}, "missing_price"),
])
def test_unknown_active_bar_cannot_release_the_slot(actions, unverified, reason):
    later_hit = {"A": {SESSIONS[1]: _bar("8.9")}, "B": {SESSIONS[1]: _bar("8.9")}}
    result = trace_slot(_seats("A", "B"), SESSIONS, later_hit, actions, unverified,
                        active_sessions=1, allow_equal=False)

    assert result["status"] == "unknown"
    assert result["path"] == [{
        "trade_date": START, "status": "unknown", "seat": 1, "original_rank": 3,
        "symbol": "A", "technical_limit": D(9), "missing_reason": reason,
    }]


def test_exhausted_candidates_keep_remaining_sessions_unassigned():
    result = trace_slot(_seats("A"), SESSIONS, {"A": {START: _bar("9.1")}}, {}, {},
                        active_sessions=1, allow_equal=False)
    assert result["status"] == "no_touch"
    assert result["path"][1:] == [
        {"trade_date": day, "status": "unassigned"} for day in SESSIONS[1:]
    ]


def test_action_before_first_assignment_invalidates_the_frozen_limit():
    days = {"A": {START: _bar("9.10")}, "B": {SESSIONS[1]: _bar("8.90")}}
    result = trace_slot(_seats("A", "B"), SESSIONS, days, {"B": {START}}, {},
                        active_sessions=1, allow_equal=False)
    assert result["status"] == "unknown"
    assert result["path"][-1] == {
        "trade_date": SESSIONS[1], "status": "unknown", "seat": 2, "original_rank": 4,
        "symbol": "B", "technical_limit": D(9), "missing_reason": "corporate_action",
    }
