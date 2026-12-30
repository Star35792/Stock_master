"""Day-close decisions and next-open reservations under alternative seat counts."""

from collections import Counter
from decimal import Decimal as D, localcontext

import pytest

from scripts.research import income_breadth as breadth, mixed_cash_orders as orders
from scripts.research.replay_pure_stock import Book
from tests.test_pure_stock_positions import CAPITAL, SYMBOLS, _case, _menu


@pytest.mark.parametrize(
    ("n", "weight"),
    [
        (True, D(".1")),
        (0, D(".1")),
        (9, D(".1")),
        (3, D(".21")),
        (3, D("0")),
        (3, D("NaN")),
        (3, 0.2),
        (6, D(".17")),
        (8, D(".125000000000000000000000000001")),
    ],
)
def test_invalid_allocation_cannot_bypass_limits_at_low_precision(n, weight):
    with localcontext(prec=2), pytest.raises(ValueError):
        orders.SeatBudget(n, weight)


def _prepare(name, **kwargs):
    book, market = _case(name, **kwargs)
    book.cash = CAPITAL
    book.prices = {}
    book.active = breadth.Signals("exit_daily") if name == "exit_daily" else breadth.policy(name)
    book.pending, book.plan = (), None
    return book, market


def _reserve(book, market):
    plan = book.active.decide(book, market, _menu(), CAPITAL)
    Book._schedule(book, market, plan, CAPITAL, set(), {}, book.cash)
    return book.pending


@pytest.mark.parametrize("stress", [False, True])
@pytest.mark.parametrize(
    ("name", "count", "shares", "total_cap"),
    [
        (breadth.FULL, 5, 900, 50000),
        (breadth.THREE, 3, 900, 30000),
        (breadth.FIVE, 5, 500, 30000),
        (breadth.EIGHT, 8, 300, 30000),
        ("exit_daily", 8, 500, 50000),
    ],
)
def test_limits_pass_from_close_through_freeze_without_leaking_to_controls(
    name, count, shares, total_cap, stress
):
    book, market = _prepare(name, stress=stress)
    pending = _reserve(book, market)
    assert [o.symbol for o in pending] == list(SYMBOLS[:count])
    assert [o.quantity for o in pending] == [shares] * count
    assert sum(o.reserve for o in pending) <= total_cap
    assert all(o.reserve <= D(total_cap) / count for o in pending)
    assert book.cash == CAPITAL and not book.holdings
    assert breadth.Signals("exit_daily").budget == orders.SeatBudget(8, D(".125"))
    assert (orders.SEATS, orders.SEAT, orders.SYMBOL) == (8, D(".125"), D(".20"))


@pytest.mark.parametrize(("price", "extra"), [("28", 100), ("31", 0)])
def test_drift_consumes_aggregate_room_but_never_forces_a_sale(price, extra):
    old = SYMBOLS[-1]
    book, market = _prepare(breadth.THREE, holdings={old: 1000})
    book.prices = {old: D(price)}
    book.cash = CAPITAL - 1000 * D(price)
    pending = _reserve(book, market)
    assert sum(o.quantity for o in pending) == extra
    assert not any(o.symbol == old or o.quantity < 0 for o in pending)
    # A separate overcommitted plan must meet the same cap at the final reservation.
    plan = {
        old: orders.Target(1000, D(".20")),
        SYMBOLS[0]: orders.Target(900, D(".20")),
        SYMBOLS[1]: orders.Target(900, D(".20")),
    }
    assert (
        orders.freeze(
            market,
            plan,
            book.holdings,
            book.prices,
            CAPITAL,
            book.cash,
            False,
            Counter(),
            budget=book.active.budget,
            tariffs=book.tariffs,
        )
        == pending
    )


def test_first_unfundable_name_is_skipped_and_filled_seats_are_left_alone():
    book, market = _prepare(breadth.FULL, prices={SYMBOLS[0]: D(100)})
    assert [o.symbol for o in _reserve(book, market)] == list(SYMBOLS[1:6])
    book, market = _prepare(breadth.FULL, holdings=dict.fromkeys(SYMBOLS[-5:], 100))
    assert not _reserve(book, market)
    assert not book.active.live


def test_industry_cash_and_pending_sales_remain_binding():
    market = _prepare(breadth.THREE)[1]
    industry = dict.fromkeys(SYMBOLS[:3], "same")
    market.industry = lambda s: industry.get(s, s)
    budget = breadth.BUDGETS[breadth.THREE]
    plan = {s: orders.Target(900, D(".2")) for s in SYMBOLS[:3]}
    frozen = orders.freeze(market, plan, {}, {}, CAPITAL, CAPITAL, False, Counter(), budget=budget)
    assert len(frozen) == 2 and sum(o.reserve for o in frozen) <= CAPITAL * orders.INDUSTRY
    shares = dict.fromkeys(SYMBOLS[-3:], 100)
    prices = dict.fromkeys(shares, D(10))
    sent = orders.freeze(
        market, plan, shares, prices, CAPITAL, D(47000), False, Counter(), budget=budget
    )
    assert len(sent) == 3 and all(o.quantity < 0 for o in sent)
    assert not orders.freeze(
        market, plan, {}, {}, CAPITAL, D(1100), False, Counter(), budget=budget
    )
    with pytest.raises(ValueError, match="seat"):
        orders.freeze(market, plan, {}, {}, CAPITAL, CAPITAL, False, Counter())
    plan[SYMBOLS[3]] = orders.Target(100, D(".2"))
    with pytest.raises(ValueError, match="seat"):
        orders.freeze(market, plan, {}, {}, CAPITAL, CAPITAL, False, Counter(), budget=budget)
