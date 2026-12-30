"""Synthetic close-time ranks and vacancy decisions for the income experiment."""

from dataclasses import replace
from decimal import Decimal as D, localcontext
from fractions import Fraction

import pytest

from scripts.research import income_selection as policy, pure_stock_selection as panel
from scripts.research.replay_pure_stock import Menu
from tests import test_pure_stock_positions as positions, test_pure_stock_selection as sample

code = sample.code


def _menu():
    stocks, inputs = sample._sample([(1, 1, 1), (2, 2, 2), (3, 3, 3), None, None])
    stocks = [
        row._replace(
            industry=row.symbol,
            liquidity=D(6 - i),
            volatility=D(3 if i == 4 else i),
            momentum_60=D(-1) if i == 5 else row.momentum_60,
        )
        for i, row in enumerate(stocks, 1)
    ]
    return Menu(positions.DAY, (), panel.day(stocks, inputs, verify=True), None)


def test_balance_uses_pre_gate_pools_exact_ties_and_missing_yield():
    close = _menu().close
    a, b, c, d = close["income"]
    assert [p.symbol for p in (a, b, c, d)] == list(map(code, range(1, 5)))
    assert (close.eligible, close.dividends) == (5, 3)
    # A has the best volatility and liquidity, but the weakest yield.
    # C shares a volatility rank with D. The fifth stock failed the trend gate.
    with localcontext(prec=1):
        assert [policy.score(close, p.symbol) for p in (a, b, c, d)] == [
            Fraction(1),
            Fraction(1, 2),
            Fraction(5, 8),
            Fraction(1),
        ]
        assert policy.reorder(close) == (b, c, a, d)
        assert close["income"] == (a, b, c, d)
        tied = replace(close, queues={"income": (d, a)})
        assert policy.reorder(tied) == (d, a)


@pytest.mark.parametrize("cash", [[], [None], [(1, 1, 1)], [None, (2, 2, 2), None]])
def test_empty_or_uninformative_yield_pool_keeps_every_candidate_in_order(cash):
    close = panel.day(*sample._sample(cash))
    assert policy.reorder(close) == close["income"]
    assert all(policy.score(close, p.symbol) == 1 for p in close["income"])


@pytest.mark.parametrize(
    "update",
    [
        {"vol_rank": None},
        {"liq_rank": True},
        {"vol_rank": -1},
        {"liq_rank": 9},
        {"yield_rank": None},
        {"yield_rank": 5},
        {"yield_rank": 1.0},
        {"yield_score": None},
    ],
)
def test_corrupt_ranks_never_turn_into_missing_dividends(update):
    close = _menu().close
    watch = dict(close.watch)
    watch[code(1)] = watch[code(1)]._replace(**update)
    with pytest.raises(ValueError, match="income"):
        policy.reorder(replace(close, watch=watch))


@pytest.mark.parametrize("stress", [False, True])
@pytest.mark.parametrize("blocked", [False, True])
def test_last_vacancy_uses_original_order_budget_and_never_sells(stress, blocked):
    holdings = dict.fromkeys(positions.SYMBOLS[:7], 100)
    unavailable = {code(2): None, code(3): D(100)} if blocked else {}
    book, market = positions._case(
        policy.NAME, holdings=holdings, prices=unavailable, stress=stress, index=1
    )
    book.prices = dict.fromkeys(holdings, D(10))
    book.cash = D(43000)
    menu = _menu()
    signal = policy.Selection()
    plan = signal.decide(book, market, menu, positions.CAPITAL)
    expected = code(1 if blocked else 2)
    assert {s: t.shares for s, t in plan.items()} == {**holdings, expected: 500}
    assert book.holdings == holdings and book.cash == D(43000)
    assert not signal.live and not signal.events and not signal.entries
    assert menu.close["income"][0].symbol == code(1)
    assert book.audit["balanced_closes"] == book.audit["balanced_reordered"] == 1
    assert book.audit["balanced_candidates"] == 4
    assert book.audit["balanced_missing_yield"] == 1
    assert book.audit["balanced_thin_pool"] == 0
    assert book.audit["balanced_targets_changed"] == int(not blocked)
    assert book.audit["balanced_names_changed"] == int(not blocked)


def test_cash_can_change_quantities_without_changing_names():
    book, market = positions._case(policy.NAME, prices={code(3): None})
    book.prices, book.cash = {}, D(7000)
    plan = policy.Selection().decide(book, market, _menu(), positions.CAPITAL)
    assert {s: t.shares for s, t in plan.items()} == {code(2): 500, code(1): 100}
    assert book.audit["balanced_targets_changed"] == 1
    assert book.audit["balanced_names_changed"] == 0


@pytest.mark.parametrize(("offset", "held"), [(3, 0), (0, 8)])
def test_prestart_and_full_book_skip_ranking(offset, held):
    book, market = positions._case(
        policy.NAME, offset=offset, holdings=dict.fromkeys(positions.SYMBOLS[:held], 100)
    )
    menu = replace(_menu(), close=None)
    assert policy.Selection().decide(book, market, menu, positions.CAPITAL) is None
    assert not book.audit["balanced_closes"]
