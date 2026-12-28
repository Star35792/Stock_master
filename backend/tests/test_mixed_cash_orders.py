from collections import Counter
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from scripts.research import mixed_cash_orders as orders
from tests.test_mixed_account_market import A, B, F, S, session


def test_worst_case_includes_minimum_brokerage_and_cannot_overdraw_one_cent():
    for s in (S, F):
        for stress in (False, True):
            up = D(11)
            price = -orders.quote(stress, s, A, "buy", up, 100).cash_change
            assert price > D(1105)
            assert orders.buy(stress, s, A, up, price) == (100, price)
            assert orders.buy(stress, s, A, up, price-D(".01")) == (0, 0)
            assert orders.buy(stress, s, A, up, price*3, 199) == (100, price)


def test_retain_exact_odd_lot_and_failed_liquidation_still_uses_sector_budget():
    day = session()
    plan = {F: orders.Target(5000, D(".125"))}
    held = {S: 1997}
    day.industries[S] = day.industry(F)
    args = day, plan, held, {S: D(10)}, D(50000), D(30030), False, Counter()
    first, = orders.freeze(*args)
    assert first.quantity == -1997
    assert not orders.freeze(*args, second=True)
    assert not orders.freeze(*args, second=True, retry={S: 1900})
    assert not orders.freeze(*args, second=True, retry={S: 1997}, invalidated={S})
    retry, = orders.freeze(*args, second=True, retry={S: 1997})
    assert retry.second and retry.quantity == first.quantity
    with pytest.raises(ValueError, match="unverified"):
        orders.freeze(*args, second=True, retry={S: 2000})


def test_new_buy_cannot_spend_sale_proceeds_and_second_batch_is_capped():
    plan = {F: orders.Target(5000, D(".125"))}
    day, audit = session(), Counter()
    sell, = orders.freeze(day, plan, {S: 5000}, {S: D(10)}, D(50000), D(), False, audit)
    assert sell.quantity == -5000
    buy, = orders.freeze(day, plan, {}, {}, D(80000), D(80000), False, audit, second=True)
    assert buy.quantity == 5000 and buy.reserve > D(5555)
    assert not orders.freeze(day, plan, {}, {}, D(50000), D(50000), False, audit,
                             second=True, invalidated={F})


def test_existing_eight_seats_cannot_expand_before_sale_even_with_money():
    names = [f"{600000+i}.SH" for i in range(8)]
    market = Row(
        day=B, industry=lambda s: s, reservation=lambda s: (D("1.10"), D(".90")),
    )
    out = orders.freeze(
        market, {F: orders.Target(500, D(".1"))}, dict.fromkeys(names, 100),
        dict.fromkeys(names, D(1)), D(50000), D(49200), False, Counter(),
    )
    assert len(out) == 8 and all(o.quantity == -100 for o in out)


def test_high_price_does_not_displace_fundable_candidate_and_no_forced_exposure():
    market = session()
    picks = [orders.rank.Pick(s, market.industry(s), D(".5"), "low") for s in (S, F)]
    audit = Counter()
    out = orders.targets(market, "blend", picks, {}, D(8000), False, audit)
    assert list(out) == [F] and audit["unaffordable"] == 1
    scaled = orders.targets(market, "scaled", picks, {}, D(8000), False, audit)
    assert scaled[F].shares < out[F].shares
    assert not orders.targets(market, "blend", (), {}, D(50000), False, audit)


def test_on_the_open_only_reject_or_fill_exact_reserved_quantity():
    day = session()
    order = orders.Order(A, S, 100, D(11), D(1108), False)
    assert orders.execute(day, order, 0, False, frozenset({S})) == (None, "action_or_halt")
    q, source = orders.execute(day, order, 0, False, set())
    assert q.amount == D(1000) and q.commission == D(5) and source == "test"
    too_soon = orders.Order(B+timedelta(days=1), S, 100, D(11), D(1108), False)
    assert orders.execute(day, too_soon, 0, False, set())[1] == "not_after_signal"
    with pytest.raises(ValueError, match="actual debit"):
        orders.execute(day, orders.Order(A, S, 100, D(11), D(970), False), 0, False, set())


@pytest.mark.parametrize(("side", "price", "rejection"), [
    (100, D(11), "limit_up"), (-100, D(9), "limit_down"),
])
def test_limit_touch_has_no_assumed_fill(side, price, rejection):
    day = session()
    day.inputs.quotes[S, B].open = price
    order = orders.Order(A, S, side, price, D(1108), False)
    assert orders.execute(day, order, 100, False, set()) == (None, rejection)
