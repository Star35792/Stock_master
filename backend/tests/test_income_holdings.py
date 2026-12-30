"""Synthetic income books. No market snapshots or account archives are required."""

from copy import copy
from dataclasses import replace
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from scripts.research import income_holdings as policy, lake_replay_audit as audit
from tests.test_mixed_cash_account import DAYS, S, environment

orders = policy.orders
SYMBOLS = tuple(f"60000{i}.SH" for i in range(8))


def _book(*, stress=False, offset=0, supplemental=False, name=policy.NAME):
    batch = environment()
    for day in DAYS:
        for i, s in enumerate(SYMBOLS):
            bar = copy(batch.inputs.quotes[S, day])
            bar.symbol = s
            batch.inputs.quotes[s, day] = bar
            batch.inputs.industries[day][s] = f"sector_{i // 2}"
            batch.policy.status[s, day] = "normal"
            batch.policy.bands[s, day] = ("test", D(11), D(9))
    setup = audit.study.ledger.Setup(name, 60, offset, supplemental, stress)
    book = audit.AuditedBook(setup, batch.funds, trace=True)
    if name == policy.NAME:
        book.active = policy.Refill()
    return book, batch


def _step(book, batch, symbols=()):
    day = DAYS[len(book.days)]
    market = batch.day(day)
    picks = tuple(orders.rank.Pick(s, market.industry(s), D(1), "income") for s in symbols)
    menu = Row(day=day, close={"income": picks})
    book.step(market, {book.setup.name: menu})
    assert book.failure is None


@pytest.mark.parametrize("stress", [False, True])
@pytest.mark.parametrize("supplemental", [False, True])
def test_additions_only_to_existing_eligible_names_on_the_next_open(stress, supplemental):
    book, batch = _book(stress=stress, supplemental=supplemental)
    _step(book, batch, SYMBOLS)
    _step(book, batch, (SYMBOLS[4], S))
    assert list(book.holdings.values()) == [500] * 8
    assert [(o.symbol, o.quantity) for o in book.pending] == [(SYMBOLS[4], 100), (S, 100)]
    assert sum(o.reserve for o in book.pending) <= book.cash
    for _ in DAYS[2:]:
        _step(book, batch)
    row = book.outcome(DAYS)
    journal, a = row["journal"], row["audit"]
    assert len(book.holdings) == 8 and book.holdings[S] == book.holdings[SYMBOLS[4]] == 600
    assert a["refill_signals"] == a["refill_orders"] == a["refill_fills"] == 2
    assert a["refill_rejects"] == a["refill_pending"] == 0
    assert len(journal["entries"]) == row["trades"] == 10 and not journal["exits"]
    assert [(e["signal"], e["opened"], e["rank"]) for e in journal["refills"]] == [
        (DAYS[1], DAYS[2], 1),
        (DAYS[1], DAYS[2], 2),
    ]
    assert journal["refill_notional"] == D(2000)
    assert journal["refill_cost"] == sum(t[6] for t in row["trace"]["fills"][8:])
    assert journal["refill_debit"] == journal["refill_notional"] + journal["refill_cost"]
    assert row["stock_gross"] == 60 and row["tax"] == 0
    assert row["final"] == D(50000) + row["stock_gross"] - row["friction"]


def test_offset_and_vacant_seats_use_unmodified_daily_book():
    a, batch = _book(offset=3)
    h, _ = _book(offset=3, name="exit_daily")
    for i, day in enumerate(DAYS):
        for book in (a, h):
            _step(book, batch, SYMBOLS[:-1] if day != DAYS[-1] else SYMBOLS)
        assert a.pending == h.pending and a.chain.digest() == h.chain.digest()
        if i < 3:
            assert not a.pending
    assert a.pending[0].symbol == SYMBOLS[-1] and not a.active.refills
    assert a.outcome(DAYS)["audit"]["refill_pending"] == 0


def test_rejection_expires_and_last_day_is_not_a_fill():
    book, batch = _book()
    batch.inputs.quotes[S, DAYS[2]].open = D(11)
    _step(book, batch, SYMBOLS)
    for i in range(1, len(DAYS)):
        _step(book, batch, (S,) if i in (1, 3, len(DAYS) - 1) else ())
    row = book.outcome(DAYS)
    a, journal = row["audit"], row["journal"]
    assert a["refill_signals"] == a["refill_orders"] == 3
    assert a["refill_rejects"] == 2 and a["refill_pending"] == 1
    assert [event.get("reason") for event in journal["refills"]] == [
        "limit_up",
        "action_or_halt",
        None,
    ]
    assert row["trades"] == 8 and journal["refill_debit"] == 0
    assert row["stock_gross"] == 50


@pytest.mark.parametrize("block", ["cash", "industry", "permission", "fees", "seat"])
def test_no_intent_when_a_lot_cannot_be_reserved(block):
    book, batch = _book()
    _step(book, batch, SYMBOLS)
    _step(book, batch)
    market = batch.day(DAYS[1])
    if block == "cash":
        book.cash = D(1000)
    if block == "fees":
        book.cash = D(1100)
    if block == "industry":
        for s in SYMBOLS[:4]:
            market.industries[s] = market.industry(S)
    if block == "permission":
        batch.policy.status[S, DAYS[1]] = "st"
    if block == "seat":
        book.prices[S] = D(13)
    pick = orders.rank.Pick(S, market.industry(S), D(1), "income")
    menu = Row(day=market.day, close={"income": (pick,)})
    assert book.active.decide(book, market, menu, book.equity[-1]) is None
    assert not book.audit["refill_signals"]


@pytest.mark.parametrize("budget", ["cash", "industry"])
def test_original_rank_gets_the_single_fundable_lot(budget):
    book, batch = _book()
    _step(book, batch, SYMBOLS)
    _step(book, batch)
    market = batch.day(DAYS[1])
    if budget == "cash":
        book.cash = D(1200)
    else:
        # Leave less than two lots of unused industry capacity at this close.
        market.industries[SYMBOLS[2]] = market.industry(S)
        book.prices[SYMBOLS[2]] = D(16)
    picks = tuple(orders.rank.Pick(s, market.industry(s), D(1), "income") for s in (SYMBOLS[1], S))
    menu = Row(day=market.day, close={"income": picks})
    equity = book.equity[-1]
    targets = book.active.decide(book, market, menu, equity)
    book._schedule(market, targets, equity, set(), {}, book.cash)
    assert [(o.symbol, o.quantity) for o in book.pending] == [(SYMBOLS[1], 100)]
    with pytest.raises(ValueError, match="still pending"):
        book.active.decide(book, market, menu, equity)


def test_refill_must_match_frozen_order_and_accounting():
    book, batch = _book()
    _step(book, batch, SYMBOLS)
    _step(book, batch, (S,))
    order = book.pending[0]
    book.pending = (replace(order, reserve=order.reserve + D("0.01")),)
    with pytest.raises(ValueError, match="unreconciled refill"):
        book.active.finish(book)
    with pytest.raises(ValueError, match="differs from order"):
        _step(book, batch)
