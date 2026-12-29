from copy import deepcopy
from dataclasses import replace
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from scripts.research import replay_mixed_priority as trial
from tests.test_mixed_cash_account import DAYS, PICKS, F, S, environment
from tests.test_replay_mixed_followups import inputs


def test_same_positive_queues_and_multipliers_for_all_eight_names():
    args = inputs()
    expected = trial.breadth.queues(*args)
    observed = trial.queues(*args)
    assert tuple(observed) == trial.NAMES
    for n in trial.CONTROLS:
        assert expected[n] == observed[n]
    for n, parent in trial.PARENTS.items():
        assert observed[n] is observed[parent]


def test_priority_only_partitions_after_global_retention_without_promoting_a_tail_holding():
    stocks = [replace(PICKS[0], symbol=f"600{i:03d}.SH") for i in range(14)]
    funds = [replace(PICKS[1], symbol=s) for s in list(trial.FUNDS)[:4]]
    actual = {stocks[3].symbol: 100, funds[1].symbol: 100, funds[-1].symbol: 200}
    before, after = trial.retained(stocks+funds, actual)
    assert before[:2] == (stocks[3], funds[1])
    assert after[0] == stocks[3]
    assert after[1:4] == tuple(stocks[:3])
    assert after[-4:] == (funds[1], funds[0], funds[2], funds[3])
    assert tuple(stocks+funds) == trial.retained(stocks+funds, {})[1]
    with pytest.raises(ValueError, match="unverified"):
        trial.retained([replace(funds[0], source="income")], {})


def synthetic(stress=False, price=None):
    # One held ETF occupies a whole slot but only a fraction of one seat.
    setup = trial.second.ledger.Setup("first_combo", 60, 0, False, stress)
    book = trial.Book(setup, environment().funds)
    book.holdings, book.prices = {F: 100}, {F: D(1)}
    book.cash, book.days = D("49900"), [DAYS[0]]
    picks = tuple(
        replace(PICKS[0], symbol=f"600{i:03d}.SH", industry=f"industry{i}")
        for i in range(8)
    ) + (PICKS[1],)
    labels = {p.symbol: p.industry for p in picks}
    market = Row(
        day=DAYS[0], industry=labels.__getitem__, mark=lambda s: D(1) if s == F else D(8),
        reservation=lambda s: (D("1.1"), D(".9")) if s == F else
        (D(1000) if s == price else D(9), D(7)),
    )
    choices = trial.second.Choices(picks, {F: D(".1")})
    return book, market, {"first_combo": choices, "inc_combo": choices}


@pytest.mark.parametrize("stress", [True, False])
def test_same_pretrade_positions_affect_plans_without_freeing_the_slot_or_cash(stress):
    book, market, offers = synthetic(stress)
    original = (book.cash, book.holdings.copy(), book.prices.copy())
    plan = book.decision(market, offers, D(50000))
    assert original == (book.cash, book.holdings, book.prices)
    assert len(plan) == 8 and F not in plan
    assert book.audit["decisions"] == book.audit["more_stock_days"] == 1
    assert book.audit["stock_seats_added"] == 1 and not book.audit["stock_seats_lost"]
    assert book.audit["prior_stock_buys"] == book.audit["priority_stock_buys"] == 7
    assert book.audit["projected_orders_changed"] == 1
    assert book.audit["projected_stock_orders_changed"] == 0
    assert book.pending == () and book.audit["orders"] == 0
    book._schedule(market, plan, D(50000), set(), {}, book.cash)
    assert len(book.pending) == book.audit["orders"] == 8
    assert book.pending[0].symbol == F and book.pending[0].quantity == -100
    assert book.audit["awaiting_sale"] == 1
    assert sum(z.reserve for z in book.pending) <= book.cash


def test_priority_does_not_fill_an_unaffordable_seat_or_invalidate_the_fund():
    book, market, offers = synthetic(price=S)
    plan = book.decision(market, offers, D(50000))
    assert len(plan) == 8 and S not in plan and F in plan
    assert plan[F].weight == D(".0125")
    assert book.audit["priority_reordered"] == 1
    assert book.audit["stock_seats_added"] == book.audit["targets_changed"] == 0


def test_candidate_drift_or_changed_order_revokes_diagnostic():
    book, market, offers = synthetic()
    with pytest.raises(ValueError, match="changed ranking"):
        book.decision(market, dict(offers, first_combo=trial.second.Choices(())), D(50000))
    plan = book.decision(market, offers, D(50000))
    book._expected = ()
    with pytest.raises(ValueError, match="reservations"):
        book._schedule(market, plan, D(50000), set(), {}, book.cash)


@pytest.mark.parametrize("s", [False, True])
def test_unchanged_first_priority_path_matches_live_fills_and_ledger(s):
    batch = environment()
    base = trial.second.ledger.Setup("inc_combo", 20, 0, s, False)
    a = trial.Book(base, batch.funds, trace=True)
    b = trial.Book(replace(base, name="first_combo"), batch.funds, trace=True)
    for i, d in enumerate(DAYS):
        choice = trial.second.Choices(tuple(PICKS) if i == 0 else ())
        both = dict(inc_combo=choice, first_combo=choice)
        for book in (a, b):
            book.step(batch.day(d), both)
    left, right = a.outcome(DAYS), b.outcome(DAYS)
    assert "blocked" not in left and "blocked" not in right
    assert left["trace"] == right["trace"]
    assert (a.holdings, a.log, a.equity, a.cash) == (b.holdings, b.log, b.equity, b.cash)
    assert b.audit["targets_changed"] == 0 and b.audit["decisions"] == 2


def test_controls_match_only_on_verified_costs_and_identical_paths():
    fields = ("data", "issuer", "capital", "fill_version", "book_version", "costs",
              "metrics", "pairs_version", "intervals", "offsets")
    rows = [dict(name=k.name, interval=k.interval, offset=k.offset, trades=1)
            for k in trial.study.settings(trial.CONTROLS)]
    frame = dict(calendar_sha256="ok", accounts=rows)
    source = dict(**dict.fromkeys(fields), continuous=frame,
                  windows=[deepcopy(frame) for _ in range(6)],
                  batches=[dict(start="a", end="b", sessions=1, stock_universe="test", cash=5)])
    trial.verify(source, source)
    for n in trial.CONTROLS:
        drift = deepcopy(source)
        next(r for r in drift["windows"][-1]["accounts"] if r["name"] == n)["trades"] += 1
        with pytest.raises(ValueError, match=n):
            trial.verify(drift, source)
    with pytest.raises(ValueError, match="batch evidence"):
        trial.verify(dict(source, batches=[dict(source["batches"][0], cash=6)]), source)
    with pytest.raises(ValueError, match="costs"):
        trial.verify(dict(source, costs="drift"), source)
