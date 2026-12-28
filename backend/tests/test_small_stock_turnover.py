from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from scripts.research import (
    challenge_small_stock_turnover as turn,
    small_stock_account as small,
)

DAYS = [date(2026, 1, 5)+timedelta(days=i) for i in range(23)]
A, B, C = DAYS[:3]
NAMES = [f"{600001+i}.SH" for i in range(17)]
S, T = NAMES[:2]


def inputs():
    quotes = {
        (s, d): Row(
            symbol=s, trade_date=d, open=D(10), close=D(10), is_suspended=False,
            adjust_type="none", quality_status="trusted", is_suspect=False, volume=1, amount=10,
        )
        for s in NAMES for d in DAYS
    }
    return Row(
        quotes=quotes, industries={d: {s: s for s in NAMES} for d in DAYS},
        suspended_days=set(), audit=Row(status=dict.fromkeys(quotes, "normal")),
        events={}, marks={},
    )


def test_entry_tie_order_cannot_override_recent_membership_or_actual_holding():
    current = set(NAMES[8:16])
    prior = set(NAMES[:8])
    older = set(NAMES[9:17])
    positions = dict.fromkeys(NAMES[:6], 100)
    positions[NAMES[8]] = 100
    for reverse, entrant in ((False, NAMES[9]), (True, NAMES[15])):
        selected, old, replaced = turn.select(
            current, [older, prior], positions, prior, reverse,
        )
        assert old == set(NAMES[:6])
        assert replaced == current-{NAMES[8], entrant}
        assert selected == old | {NAMES[8], entrant}
        assert len(selected) == 8
    assert turn.select(current, [prior, current], positions, prior)[0] == current
    assert not turn.select(current, [prior], positions, set())[1]
    with pytest.raises(ValueError):
        turn.select(current, [prior, prior, prior], positions, prior)


def held(kind, market, shares):
    book = kind(small.Costs("base"), market.audit)
    book.positions = defaultdict(int, shares)
    book.cash = small.CASH-D(10)*sum(shares.values())
    book.mark(A, market)
    return book


def test_one_miss_can_never_top_up_and_second_miss_or_warning_requests_exit():
    for eligible in (True, False):
        market = inputs()
        book = held(turn.Buffered, market, {S: 100})
        book.history = [set(NAMES[:8])]
        current = dict.fromkeys(NAMES[8:16], D(".0625"))
        if not eligible:
            market.audit.status[S, A] = "st"
        book.allocate(A, market, current, False)
        assert book.history[-1] == set(current)
        if eligible:
            assert S not in book.pending and book.kept == {S}
            assert book.swaps == [(A, [S], [NAMES[15]])]
            book.pending.clear()
            book.mark(B, market)
            book.allocate(B, market, current, False)
            assert not book.kept
        assert book.pending[S].quantity == -100
        assert book.positions[S] == 100 and book.cash == 49000


@pytest.mark.parametrize(("shares", "skipped"), [(200, True), (500, False)])
def test_survivor_adjustment_can_only_stop_within_target_budget(shares, skipped):
    market = inputs()
    book = held(turn.Drift, market, {S: shares, NAMES[10]: 100})
    book.allocate(A, market, dict.fromkeys(NAMES[:8], D(".0625")), False)
    assert (S not in book.pending) == skipped
    assert book.pending[NAMES[10]].quantity == -100
    assert all(s in book.pending for s in NAMES[1:8])
    assert book.counts["unchanged_lot"] == int(skipped)
    assert not book.swaps


def test_suspended_exit_keeps_stock_and_does_not_fund_a_new_order():
    data = inputs()
    book = held(turn.Both, data, {S: 100})
    data.suspended_days.add((S, B))
    book.history = [set(NAMES[:8])]
    book.cash = D(10)
    book.mark(B, data)
    book.allocate(B, data, dict.fromkeys(NAMES[8:16], D(".0625")), False)
    assert not book.kept and not book.pending and book.retry_sells[S] == 0
    assert book.positions[S] == 100 and book.cash == 10


def test_budget_industry_and_single_name_are_checked_together():
    data = inputs()
    plan = dict.fromkeys(NAMES[:8], 300)
    assert turn.within_plan(plan, data, A, small.CASH)
    assert not turn.within_plan({S: 1100}, data, A, small.CASH)
    data.industries[A] = dict.fromkeys(NAMES, "one")
    assert not turn.within_plan(plan, data, A, small.CASH)
    assert turn.within_plan({S: 0}, data, A, small.CASH)


def test_clean_opportunity_is_after_selection_and_uses_open_to_open():
    data = inputs()
    data.quotes[S, A].open = D(19)
    data.quotes[S, DAYS[21]].open = D(12)
    data.quotes[T, DAYS[21]].close = D(8)
    args = (DAYS, data, A, [S], [T])
    assert turn.opportunity(*args) == ("paired", D(".2"))
    assert turn.opportunity(DAYS[:-2], *args[1:]) == ("boundary", None)
    data.events[C] = {S: object()}
    assert turn.opportunity(*args) == ("action", None)
    data.events.clear()
    data.suspended_days.add((T, C))
    assert turn.opportunity(*args) == ("suspended", None)
    data.suspended_days.clear()
    del data.quotes[S, C]
    assert turn.opportunity(*args) == ("missing_or_non_normal", None)
    with pytest.raises(ValueError):
        turn.opportunity(DAYS, data, A, [S], [S])
