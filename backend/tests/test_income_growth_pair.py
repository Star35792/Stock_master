"""Synthetic filing comparisons and H one-seat reservations. No archived accounts."""

from dataclasses import FrozenInstanceError, replace
from decimal import Decimal as D, localcontext
from fractions import Fraction
from types import SimpleNamespace as Row

import pytest

from app.strategies.income_filings import Change
from scripts.research import income_growth_pair as rule
from tests.test_income_holdings import DAYS, SYMBOLS, _book, orders

A, B = SYMBOLS[:2]
X, Y = "601001.SH", "601002.SH"
CHIP, CARS = "半导体", "乘用车"
EQUITY = D(50000)


def _change(s, profit, operating, *, bank=False):
    base = (s, DAYS[1], 2024, 1, "a" * 64)
    if bank:
        return Change(*base, "bank", D(profit), D(100), npl_pct=D(operating), prior_npl_pct=D(2))
    return Change(*base, "ordinary", D(profit), D(100), D(operating), D(100))


def _queue(market, names):
    return {"income": tuple(orders.rank.Pick(s, market.industry(s), D(1), "income") for s in names)}


def _case(*, bank=False, stress=False):
    book, batch = _book(name="exit_daily", stress=stress)
    book.days = DAYS[:3]
    book.holdings = dict.fromkeys(reversed(SYMBOLS), 500)
    book.prices, book.cash = dict.fromkeys(SYMBOLS, D(10)), D(10000)
    market = batch.day(book.days[-1])
    old, new = ("银行Ⅱ", "申万-4801") if bank else (CHIP, CARS)
    market.industries.update({A: old, B: old, X: new, Y: new})
    market._limits.update(dict.fromkeys((*SYMBOLS, X, Y), (D(11), D(9))))
    filings = {
        A: _change(A, 110, "1.8" if bank else 105, bank=bank),
        X: _change(X, 125, "1.7" if bank else 115, bank=bank),
    }
    menu = Row(day=market.day, filings=filings, close=_queue(market, (X,)))
    return book, market, menu, dict.fromkeys(SYMBOLS, DAYS[1]), set()


def _choose(case, *, profit_only=False):
    book, market, menu, opened, used = case
    return rule.choose(book, market, menu, EQUITY, opened, used, profit_only=profit_only)


@pytest.mark.parametrize("bank", [False, True])
def test_cross_label_growth_on_both_sides_ties_by_original_rank_then_incumbent_symbol(bank):
    case = _case(bank=bank)
    book, market, menu, opened, used = case
    items = menu.filings
    items.update({B: replace(items[A], symbol=B), Y: replace(items[X], symbol=Y)})
    menu.close = _queue(market, (B, Y, X))
    original = book.holdings.copy(), book.prices.copy(), book.cash, dict(items), dict(opened)
    pair = _choose(case)
    assert pair == rule.Pair(items[A], items[Y], 2, 500)
    assert original == (book.holdings, book.prices, book.cash, items, opened)
    assert not used and not book.pending and not book.active.live
    assert book.audit["growth_pair_eligible"] == 4
    assert all(k.startswith("growth_pair_") for k in book.audit)
    with pytest.raises(FrozenInstanceError):
        pair.quantity = 0
    used.update({(A, 2024), (Y, 2024)})
    assert _choose(case) == rule.Pair(items[B], items[X], 3, 500)


def test_profit_gap_beats_rank_even_below_normal_decimal_precision():
    case = _case()
    _, market, menu, _, _ = case
    menu.close = _queue(market, (X, Y))
    items = menu.filings
    items[Y] = replace(items[X], symbol=Y, profit=D("125.000000000000000000000000000001"))
    assert _choose(case) == rule.Pair(items[A], items[Y], 2, 500)
    with localcontext(prec=2):
        assert rule._advantage(items[A], items[Y], False) == Fraction(15, 100) + Fraction(1, 10**32)
        tiny = replace(items[X], cash=D("105.0000000000000001"))
        assert rule._advantage(items[A], tiny, False) == Fraction(15, 100)
        old = _change(A, 110, "1.8", bank=True)
        new = _change(X, 125, "1.799999999999999999", bank=True)
        assert rule._advantage(old, new, False) == Fraction(15, 100)


def test_larger_profit_ratio_need_not_be_the_larger_gain_over_the_incumbent():
    case = _case()
    _, market, menu, _, _ = case
    market.industries.update({B: "银行Ⅱ", Y: "申万-4801"})
    menu.filings[B] = _change(B, 250, "1.8", bank=True)
    menu.filings[Y] = _change(Y, 260, "1.6", bank=True)
    menu.close = _queue(market, (Y, X))
    assert _choose(case) == rule.Pair(menu.filings[A], menu.filings[X], 2, 500)
    market._limits[A] = D(11), None
    assert _choose(case) == rule.Pair(menu.filings[B], menu.filings[Y], 1, 500)


def test_cache_cannot_turn_boolean_batch_into_verified_report():
    case = _case()
    _, market, menu, _, _ = case
    pair = _choose(case)
    menu.filings[X] = replace(pair.target, batch_id=True)
    assert _choose(case) is None and not rule.recheck(pair, market, menu)


@pytest.mark.parametrize(
    "bank,old,new",
    [
        (False, 90, 100),
        (False, 110, 110),
        (False, 120, 115),
        (True, "2.5", "2"),
        (True, "1.9", "1.9"),
        (True, "1.5", "1.7"),
    ],
)
def test_only_profit_control_removes_both_operating_hurdles(bank, old, new):
    case = _case(bank=bank)
    case[2].filings.update({A: _change(A, 105, old, bank=bank), X: _change(X, 140, new, bank=bank)})
    assert _choose(case) is None
    assert _choose(case, profit_only=True).target.symbol == X


@pytest.mark.parametrize("old,new", [(70, 100), (105, 105), (130, 115)])
def test_strict_target_profit_growth_and_dominance_are_always_required(old, new, monkeypatch):
    case = _case()
    case[2].filings.update({A: _change(A, old, 100), X: _change(X, new, 140)})
    monkeypatch.setattr(case[1], "reservation", lambda s: pytest.fail("priced a rejected pair"))
    assert _choose(case) is _choose(case, profit_only=True) is None


@pytest.mark.parametrize(
    "field,value",
    [
        ("day", DAYS[2]),
        ("day", DAYS[3]),
        ("year", 2023),
        ("year", 2022),
        ("sha256", "bad"),
        ("batch_id", 0),
        ("symbol", Y),
    ],
)
def test_unusable_or_different_year_filings_never_supply_a_target(field, value):
    case = _case()
    items = case[2].filings
    items[X] = replace(items[X], **{field: value})
    assert _choose(case) is _choose(case, profit_only=True) is None


def test_buy_day_counts_for_publication_but_newly_filled_stock_is_not_yet_an_incumbent():
    case = _case()
    book, _, menu, opened, used = case
    for symbol in (X, A):
        menu.filings[symbol] = replace(menu.filings[symbol], day=DAYS[0])
    assert _choose(case) is None
    menu.filings[X] = replace(menu.filings[X], day=opened[A])
    assert _choose(case) is not None
    opened[A] = DAYS[2]
    assert _choose(case) is None
    opened[A] = DAYS[1]
    menu.filings[X] = replace(menu.filings[X], day=DAYS[0])
    menu.filings[A] = replace(menu.filings[A], day=opened[A])
    used.update({(A, 2023), (X, 2023)})
    assert _choose(case) is not None
    book.active.live[A] = {}
    assert _choose(case) is None
    book.active.live.clear()
    del book.holdings[B]
    assert _choose(case) is None


def test_unrelated_categories_or_inconsistent_current_industries_are_not_comparable():
    case = _case()
    _, market, menu, _, _ = case
    market.industries[X] = CHIP
    assert _choose(case) is None
    market.industries[X] = "银行Ⅱ"
    menu.close = _queue(market, (X,))
    menu.filings[X] = _change(X, 130, "1.3", bank=True)
    assert _choose(case, profit_only=True) is None
    market.industries[A] = "申万-4801"
    assert _choose(case) is None


@pytest.mark.parametrize("stress", [False, True])
def test_no_future_sale_proceeds_and_every_fee_included_in_one_lot(stress):
    case = _case(stress=stress)
    book, market, _, _, _ = case
    cost = -orders.quote(stress, X, market.day, "buy", D(11), 100, tariffs=book.tariffs).cash_change
    book.cash = cost - D(".01")
    assert _choose(case) is None
    book.cash = cost
    assert _choose(case).quantity == 100
    market._limits[A] = D(11), None
    assert _choose(case) is None and book.audit["growth_pair_no_floor"] == 1


@pytest.mark.parametrize("up", [None, D("62.5"), D(90)])
def test_unfunded_better_target_does_not_hide_next_executable_pair(up):
    case = _case()
    book, market, menu, _, _ = case
    menu.filings[Y] = _change(Y, 120, 120)
    menu.close = _queue(market, (X, Y))
    market._limits[X] = up, D(9)
    assert _choose(case) == rule.Pair(menu.filings[A], menu.filings[Y], 2, 500)
    assert book.audit["growth_pair_unfunded"] == 1


def test_release_only_the_selected_seat_and_its_own_industry_capacity():
    case = _case()
    book, market, menu, _, _ = case
    market.industries.update(dict.fromkeys(SYMBOLS[1:5], CARS))
    menu.filings[B] = _change(B, 115, 110)
    # Selling A would leave four 5,000 CNY car holdings. Selling B releases only 5,000.
    assert _choose(case) == rule.Pair(menu.filings[B], menu.filings[X], 1, 400)
    assert book.audit["growth_pair_unfunded"] == 1


@pytest.mark.parametrize("change", ["old", "target", "absent", "sector", "removed", "expired"])
def test_priority_only_for_the_original_reports_current_category_and_still_ranked_target(change):
    case = _case()
    _, market, menu, _, _ = case
    pair = _choose(case)
    market.day = menu.day = DAYS[3]
    market.industries[X] = CHIP
    menu.close = _queue(market, (Y, X))
    assert rule.recheck(pair, market, menu)
    if change in ("old", "target"):
        item = getattr(pair, change)
        menu.filings[item.symbol] = replace(item, sha256="b" * 64)
    elif change == "absent":
        del menu.filings[A]
    elif change == "sector":
        market.industries[A] = "银行Ⅱ"
    elif change == "removed":
        menu.close = _queue(market, (Y,))
    else:
        market.day = menu.day = DAYS[3].replace(year=2026, month=5)
    assert not rule.recheck(pair, market, menu)
