"""Pure-stock close plans, with synthetic prices, holdings and commission boundaries."""

from collections import Counter
from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from scripts.research import mixed_cash_account as ledger, pure_stock_positions as positions

orders = positions.orders
SYMBOLS = tuple(f"600{i:03d}.SH" for i in range(1, 17))
CAPITAL = D("50000")
DAY = date(2025, 5, 21)


def _menu(n=10, *, previous=None, fragile=()):
    def picks(symbols, source):
        return tuple(orders.rank.Pick(s, s, D(), source) for s in symbols)

    names = SYMBOLS[:n]
    income = picks(names, "income")
    return Row(
        day=DAY, previous=previous, old=picks(reversed(names), "old"),
        close=dict(
            income=income, floor=picks(reversed(names), "floor"),
            volume=picks(names[:1], "volume"), cut=picks(names[-1:], "cut"),
            fragile=tuple(income[i] for i in fragile),
        ),
    )


def _case(
    name, *, holdings=None, stress=False, tariffs=orders.HUAXIN, limit="11", prices=None,
    offset=0, interval=60, index=0,
):
    book = Row(
        setup=ledger.Setup(name, interval, offset, False, stress), tariffs=tariffs,
        audit=Counter(), holdings=dict(holdings or {}),
        days=[DAY-timedelta(days=i) for i in range(index, -1, -1)],
    )
    market = Row(
        day=DAY, mark=lambda s: D("10"), industry=lambda s: s,
        reservation=lambda s: ((prices or {}).get(s, D(limit)), D("9")),
    )
    return book, market


@pytest.mark.parametrize("name", ["old", "inc_stocks"])
@pytest.mark.parametrize("tariff", [orders.HUAXIN, orders.TARIFFS])
@pytest.mark.parametrize("stress", [False, True])
def test_controls_keep_order_count_and_original_fee_path(name, tariff, stress):
    menu = _menu()
    held = {SYMBOLS[9]: 103}
    book, market = _case(name, holdings=held, stress=stress, tariffs=tariff)
    picks = menu.old if name == "old" else menu.close["income"]
    counts = Counter()
    expected = orders.targets(
        market, "blend", picks, held, CAPITAL, stress, counts, tariffs=tariff,
    )
    actual = positions.decision(book, market, menu, CAPITAL)
    assert list(actual.items()) == list(expected.items())
    assert dict(book.audit) == dict(counts)
    assert book.holdings == held


@pytest.mark.parametrize(("stress", "price"), [(False, "62.39"), (True, "62.15")])
def test_personal_and_original_budget_fit_different_lot_counts(stress, price):
    menu = _menu(1)
    for tariff, n in ((orders.HUAXIN, 1), (orders.TARIFFS, 0)):
        book, market = _case("inc_stocks", limit=price, stress=stress, tariffs=tariff)
        plan = positions.decision(book, market, menu, CAPITAL)
        assert len(plan) == n
        if n:
            assert plan[SYMBOLS[0]].shares == 100


@pytest.mark.parametrize("name", positions.NAMES)
def test_clock_wait_is_distinct_from_an_empty_decision(name):
    menu = _menu(0, previous=frozenset())
    for index in (0, 3, 22, 23, 63):
        book, market = _case(name, offset=3, interval=60, index=index)
        plan = positions.decision(book, market, menu, CAPITAL)
        if index in (3, 63):
            assert plan == {} and book.audit["decisions"] == 1
        else:
            assert plan is None and not book.audit
    book, market = _case(name, offset=3, interval=20, index=23)
    assert positions.decision(book, market, menu, CAPITAL) == {}


@pytest.mark.parametrize(("name", "source"), [
    ("floor", "floor"), ("cut", "cut"), ("volume", "volume"),
])
def test_selection_changes_only_the_incoming_list(name, source):
    menu = _menu()
    book, market = _case(name)
    plan = positions.decision(book, market, menu, CAPITAL)
    assert list(plan) == [p.symbol for p in menu.close[source][:8]]
    assert book.audit["candidate_changes"] == 1
    assert book.audit["target_names_changed"] == 1
    assert book.audit["decisions"] == 1 and book.audit["selected"] == len(plan)


@pytest.mark.parametrize(("name", "source"), [("retain8", "income"), ("floor_retain8", "floor")])
def test_holdings_outside_first_eight_stay_in_their_original_place(name, source):
    menu = _menu()
    names = [p.symbol for p in menu.close[source]]
    held = {names[2]: 100, names[9]: 300}
    book, market = _case(name, holdings=held)
    plan = positions.decision(book, market, menu, CAPITAL)
    assert list(plan) == [names[2], *names[:2], *names[3:8]]
    assert book.audit["retention_reordered"] == 1
    assert book.audit["retention_targets_changed"] == 1
    assert book.audit["decisions"] == 1 and book.audit["selected"] == 8
    assert book.holdings == held
    # Two unaffordable candidates leave room for both back ranks, in original order.
    book, market = _case(name, holdings=held, prices=dict.fromkeys(names[:2], D("100")))
    plan = positions.decision(book, market, menu, CAPITAL)
    assert list(plan) == names[2:]
    assert book.audit["unaffordable"] == 2


def test_fragility_and_uniform_budgets_use_all_positive_picks_before_capacity():
    menu = _menu(10, fragile=(0, 9))
    targets = {}
    for name in ("jump_half", "uniform"):
        book, market = _case(name)
        targets[name] = positions.decision(book, market, menu, CAPITAL)
        assert list(targets[name]) == list(SYMBOLS[:8])
        assert book.audit["fragile_names"] == 2
        assert book.audit["sized_names"] == (2 if name == "jump_half" else 10)
        assert book.audit["decisions"] == 1 and book.audit["selected"] == 8
    assert targets["jump_half"][SYMBOLS[0]].weight == D("0.0625")
    assert targets["jump_half"][SYMBOLS[1]].weight == D("0.125")
    assert all(v.weight == D("0.1125") for v in targets["uniform"].values())


def test_fragile_budget_can_change_selected_stocks_but_starter_cannot_refill():
    menu = _menu(9, previous=frozenset(SYMBOLS[1:]), fragile=(0,))
    prices = {SYMBOLS[0]: D(40)}
    for name, expected in (
        ("jump_half", SYMBOLS[1:9]), ("starter", SYMBOLS[1:8]),
    ):
        book, market = _case(name, index=60, prices=prices)
        plan = positions.decision(book, market, menu, CAPITAL)
        assert tuple(plan) == expected
        assert book.audit["decisions"] == 1 and book.audit["selected"] == len(expected)
        assert book.audit["target_names_changed"] == 1
        if name == "starter":
            assert book.audit["starter_half"] == book.audit["starter_removed"] == 1
        else:
            assert book.audit["vs_uniform_names_changed"] == 1


def test_starter_limits_only_newly_admitted_first_purchases_using_real_fees():
    a, b, c, d = SYMBOLS[:4]
    menu = _menu(4, previous=frozenset([b]))
    held = {c: 100}
    for history, index in ((True, 60), (True, 0), (False, 0)):
        # A reset window may begin with 20 days of prior public signals and no earlier trades.
        book, market = _case("starter", holdings=held, index=index, prices={d: D("31.18")})
        plan = positions.decision(book, market, menu if history else _menu(4), CAPITAL)
        baseline = orders.targets(
            market, "blend", menu.close["income"], held, CAPITAL, False, Counter(),
            tariffs=orders.HUAXIN,
        )
        assert list(plan) == list(baseline)
        assert plan[b] == baseline[b] and plan[c] == baseline[c]
        if history:
            assert plan[a] == orders.Target(200, D("0.0625"))
            assert plan[d] == orders.Target(100, D("0.0625"))
            assert all(plan[k].shares <= v.shares for k, v in baseline.items())
            assert book.audit["starter_new"] == 3 and book.audit["starter_half"] == 2
            assert book.audit["starter_shrunk"] == 2
        else:
            assert plan == baseline and not book.audit["starter_history"]


def test_no_implicit_fallback_for_unknown_tariff_clock_or_shortlists():
    book, market = _case("starter", index=60)
    with pytest.raises(ValueError, match="lagged"):
        positions.decision(book, market, _menu(), CAPITAL)
    book, market = _case("uniform")
    with pytest.raises(ValueError, match="ordered subset"):
        positions.decision(book, market, _menu(4, fragile=(2, 1)), CAPITAL)
    menu = _menu()
    menu.close["income"] = (orders.rank.Pick("510300.SH", "ETF", D(), "income"),)
    with pytest.raises(ValueError, match="shortlist"):
        positions.decision(book, market, menu, CAPITAL)
    for cfg in (
        _case("unknown"), _case("retain8", tariffs=orders.TARIFFS), _case("old", interval=15),
    ):
        with pytest.raises(ValueError, match="policy"):
            positions.decision(*cfg, _menu(), CAPITAL)
    menu.day += timedelta(days=1)
    with pytest.raises(ValueError, match="close"):
        positions.decision(book, market, menu, CAPITAL)
