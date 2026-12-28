from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from app.backtest.stock_scenario import ExDateEvent
from scripts.research import match_main_board_starts as matched
from tests.test_main_board_account import DAYS, WEIGHT, A, C, E, F, S, simulated


def test_all_starts_share_the_initial_basket_but_no_pre_start_retention():
    names = [f"{i:06d}.SZ" for i in range(1, 17)]
    days = [A + timedelta(days=i) for i in range(240)]
    tape = [(d, [(s, 1) for s in (names if i < 20 else names[::-1])]) for i, d in enumerate(days)]
    plans = matched.strategies(tape)
    for first in range(60):
        for clock in (20, 60):
            weights = matched.scheduled(plans, clock, first, "trend", days, 0)
            assert list(weights) == days[first::clock]
            assert set(weights[days[first]]) == set(names[:8] if first < 20 else names[8:])
            for edge in (12, 20, 39, 60, 93):
                before = matched.scheduled(plans, clock, first, "trend", days[:edge], 0)
                after = matched.scheduled(plans, clock, first, "trend", days[edge:], edge)
                assert before | after == weights
                assert not before.keys() & after.keys()
    # Offset 20 was reset even though offset zero would retain the old eight on that date.
    assert plans[20, 0][days[20]] != plans[20, 20][days[20]]


def deferred(mode, pool):
    item = Row(
        symbol=S, ex_date=C, source_name="fixture", id=11, record_date=None, payment_date=None,
        rights_issue_ratio=None, rights_issue_price=None, split_ratio=None,
        cash_dividend=D("0.113"), bonus_share_ratio=D(), transfer_share_ratio=None,
        action_type="cash_dividend",
    )
    states = {
        (S, d): [("suspended" if d == C else "normal", "fixture", 1, A, None)] for d in DAYS
    }
    state = matched.Account(mode, pool)
    state.book.facts = matched.suspended.Sources(states, {(S, C): [item]}, "test")
    return state


@pytest.mark.parametrize(("mode", "credit"), [("defer_floor", "56.5"), ("defer_stress", "45.2")])
def test_no_early_cash_no_lookahead_and_no_synthetic_ex_day_fill(mode, credit):
    events = {d: {S: ExDateEvent(D(), D(), "unsupported")} if d == C else {} for d in DAYS}
    weights = {A: {S: WEIGHT}}
    state, row = simulated(
        weights, mode=mode, suspended={C}, events=events, factory=deferred,
    )
    b = state.book
    assert "total" in row and len(b.trades) == 1
    assert b.daily[1].cash == b.daily[2].cash == b.trades[0].cash_after
    assert b.daily[1].market_value == b.daily[2].market_value == D(5000)
    assert b.daily[3].cash - b.daily[2].cash == D(credit)
    assert state.outcome(DAYS, [A], [4])["released"][0]["released"] == str(E)
    _, strict = simulated(weights, suspended={C}, events=events)
    assert "missing ex-date quote" in strict["blocked"]
    _, boundary = simulated(
        weights, mode=mode, suspended={C}, events=events, factory=deferred, split=3,
    )
    assert "unsettled at end" in boundary["blocked"] and "total" not in boundary


def test_second_segment_ledger_starts_with_cash_instead_of_equity():
    def later_event(mode, pool):
        state = deferred(mode, pool)
        sources = state.book.facts
        sources.states[S, C] = [("normal", "fixture", 1, A, None)]
        sources.states[S, E] = [("suspended", "fixture", 1, A, None)]
        rows = sources.actions.pop((S, C))
        rows[0].ex_date = E
        sources.actions[S, E] = rows
        return state

    events = {d: {S: ExDateEvent(D(), D(), "unsupported")} if d == E else {} for d in DAYS}
    state, row = simulated(
        {A: {S: WEIGHT}}, mode="defer_floor", suspended={E}, events=events,
        factory=later_event, split=2,
    )
    assert state.book.daily[1].cash == D("44987.45")
    assert state.book.released[0]["released"] == F
    assert row["final"] == D("50043.95")


def test_references_cannot_silently_cross_cost_models():
    line = dict(interval=20, offset=0, name="half", mode="base", row={"total": "1"})
    second = dict(line, mode="stress", row={"same_as": "base"})
    with pytest.raises(ValueError, match="scenario reference"):
        matched.index({"accounts": [line, second]})
    with pytest.raises(ValueError, match="duplicate"):
        matched.index({"accounts": [line, line]})
    selected = dict(line, mode="decline_floor", row={"same_as": "base"})
    prior = dict(line, row={"prior": True})
    got = matched.index(
        {"accounts": [prior, selected]}, earlier=matched.index({"accounts": [line]}),
    )
    assert got[20, 0, "half", "decline_floor"] == {"total": "1"}
    with pytest.raises(ValueError, match="scenario reference"):
        matched.index({"accounts": [line, dict(selected, row={"same_as": "base", "total": 9})]})
    with pytest.raises(ValueError, match="prior reference"):
        matched.index({"accounts": [dict(prior, row={"prior": 1})]}, earlier=got)
