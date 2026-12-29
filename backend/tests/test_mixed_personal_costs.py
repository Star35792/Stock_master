"""Personal commissions in a mixed order book, alongside the unchanged archival schedule."""

from collections import Counter
from dataclasses import FrozenInstanceError
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from scripts.research import mixed_position_policy as positions
from tests.test_mixed_account_market import A, B, F, S, session
from tests.test_mixed_cash_account import DAYS, PICKS, account, environment

orders = account.orders
PERSONAL = orders.HUAXIN
# Whole synthetic trace rows before personal rates, 1ef6822. Index by stress and supplemental.
LEGACY = (
    ("18a7b69849e842f260b8fc033854b454a23d91db4641024acda0088e9d160c9e",
     "a67588194717b8fcb9536562852f43183df29c6bb535201a2b5dca4ca85d82ad"),
    ("b7a878ab2c027874f0c74712fc7c2a7439ff3f66eac83f6f5a26013d56b49795",
     "55da563b4fccbc4470dc7c4b1d253831e7252d24e692deffe376c7158606ce51"),
)


class Personal(account.Book):
    tariffs = PERSONAL


def test_immutable_tables_and_archived_precision_witness_share_only_matching_costs():
    assert account.Book.tariffs is orders.TARIFFS
    assert orders.TARIFFS == tuple(orders.research_costs(stress=s) for s in (False, True))
    with pytest.raises(FrozenInstanceError):
        PERSONAL[0].fund.minimum = D(5)
    orders._cached_quote.cache_clear()
    args = False, S, A, "buy"
    legacy = orders.quote(*args, D("9.77"), 100)
    direct = orders.quote(*args, D("9.7700"), 100, tariffs=PERSONAL)
    stress = orders.quote(True, *args[1:], D("9.77"), 100, tariffs=PERSONAL)
    assert orders._cached_quote.cache_info().misses == 3
    assert legacy.commission == 5 and direct.commission == stress.commission == 1
    assert stress.impact > direct.impact
    warm = orders._cached_quote(*args, D("9.7700"), 100)
    assert warm is legacy and str(warm.fill_price) == "9.77"
    for table, expected in ((orders.TARIFFS, legacy), (PERSONAL, direct)):
        fresh = orders.quote(*args, D("9.770"), 100, tariffs=table)
        assert fresh == expected and str(fresh.fill_price) == "9.770"
    assert orders._cached_quote.cache_info().hits == 3
    for invalid in (None, list(PERSONAL), PERSONAL[:1], (PERSONAL[0], None)):
        with pytest.raises(ValueError, match="fee scenario"):
            orders.quote(*args, D("9.77"), 100, tariffs=invalid)
    with pytest.raises(ValueError, match="fee scenario"):
        orders.quote(0, *args[1:], D("9.77"), 100, tariffs=PERSONAL)


@pytest.mark.parametrize("stress", [False, True])
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("s,minimum,large", [(S, "1", "13"), (F, ".50", "5")])
def test_only_brokerage_changes_on_both_sides_at_and_above_the_floor(
    s, minimum, large, stress, side,
):
    model = PERSONAL[stress]
    assert model.impact_bps == (50 if stress else 15)
    assert model.stock.bundled == model.fund.bundled == (not stress)
    assert model.stock.rate == D("0.00013") and model.fund.rate == D("0.00005")
    for n, expected in ((100, D(minimum)), (10000, D(large))):
        args = stress, s, A, side, D("10.00"), n
        personal = orders.quote(*args, tariffs=PERSONAL)
        old = orders.quote(*args)
        assert personal.commission == expected
        assert old.commission == (5 if n == 100 else 15)
        assert personal.cash_change-old.cash_change == old.commission-expected
        assert personal.impact == old.impact
        assert personal.transfer_fee == old.transfer_fee
        assert personal.exchange_fee == old.exchange_fee
        assert personal.stamp_duty == old.stamp_duty
        assert bool(personal.stamp_duty) == (s == S and side == "sell")
        assert bool(personal.exchange_fee) is stress


@pytest.mark.parametrize("stress", [False, True])
@pytest.mark.parametrize("s", [S, F])
def test_one_lot_at_the_last_cent_survives_sizing_and_both_reservation_batches(s, stress):
    market = session()
    limit, _ = market.reservation(s)
    price = -PERSONAL[stress].quote(orders.asset(s), B, "buy", limit, 100).cash_change
    equity = price*8
    candidates = {"blend": [p for p in PICKS if p.symbol == s]}
    batch = environment()
    for cls in (Personal, account.Book):
        book = cls(account.Setup("blend", 20, 0, False, stress), batch.funds)
        book.days.append(B)
        plan = book.decision(market, candidates, equity)
        if cls is account.Book:
            assert not plan
            continue
        assert plan[s].shares == 100
        assert not book.decision(market, candidates, equity-D(".01"))
        book._schedule(market, plan, equity, set(), {}, price-D(".01"))
        assert not book.pending
        book._schedule(market, None, equity, set(), {}, price)
        buy, = book.pending
        assert buy.second and buy.reserve == price and buy.quantity == 100
        initial, = orders.freeze(
            market, plan, {}, {}, equity, price, stress, Counter(), tariffs=PERSONAL,
        )
        assert not initial.second and initial.reserve == price


def test_a_small_odd_lot_exit_needs_the_right_selling_fee_in_both_batches():
    market = session(close=D(".50"))
    args = market, {}, {S: 1}, {S: D(".50")}, D("1.05"), D(".55"), False
    # The sale floor is 0.45. 0.55 cash covers the personal minimum of 1.00.
    for second in (False, True):
        opts = dict(second=second, retry={S: 1} if second else None)
        held, = orders.freeze(*args, Counter(), tariffs=PERSONAL, **opts)
        assert held.quantity == -1 and held.reserve == D(".55") and held.second == second
        assert not orders.freeze(*args, Counter(), **opts)


@pytest.mark.parametrize("stress", [False, True])
@pytest.mark.parametrize("s,price,skip", [
    (S, "6.66", True), (S, "6.67", False), (F, "3.333", True), (F, "3.334", False),
])
def test_fifteen_bp_guard_prices_the_actual_top_up_under_the_accounts_table(s, price, skip, stress):
    p = D(price)
    m = session(close=p if s == S else D(10))
    m.batch.funds.bars[F, B].close = p
    equity = ((m.reservation(s)[0]+p)*100+10)*8
    inputs = tuple(x for x in PICKS if x.symbol == s), None, m, {s: 100}, equity, stress
    audit = Counter()
    assert positions.targets("base", *inputs, Counter(), tariffs=PERSONAL)[s].shares == 200
    assert positions.targets("fee", *inputs, Counter())[s].shares == 100
    plan = positions.targets("fee", *inputs, audit, tariffs=PERSONAL)
    assert plan[s].shares == (100 if skip else 200)
    assert audit["fee_topups"] == 1 and audit["fee_skipped"] == int(skip)


def test_reordered_industry_branch_and_baseline_respect_the_same_personal_seat_budget():
    labels = {S: "bank", "600001.SH": "bank", F: "chip"}
    m = Row(
        day=A, industry=labels.__getitem__, mark=lambda s: D(10),
        reservation=lambda s: (D(11), D(9)),
    )
    picks = tuple(orders.rank.Pick(s, group, D(1), "test") for s, group in labels.items())
    inputs = picks, None, m, {}, D(1103*8), False
    audit = Counter()
    assert not positions.targets("industry", *inputs, Counter())
    assert list(positions.targets("base", *inputs, Counter(), tariffs=PERSONAL)) == list(labels)
    plan = positions.targets("industry", *inputs, audit, tariffs=PERSONAL)
    assert list(plan) == [S, F, "600001.SH"] and audit["industry_order_only"] == 1
    assert audit["industry_sectors_before"] == audit["industry_sectors_after"] == 2


@pytest.mark.parametrize("stress", [False, True])
@pytest.mark.parametrize("supplemental", [False, True])
def test_interleaved_books_reconcile_retry_fees_tax_and_legacy_trace(stress, supplemental):
    batch = environment(ex=19)
    batch.inputs.quotes[S, DAYS[21]].open = D(9)
    setup = account.Setup("blend", 20, 0, supplemental, stress)
    old = account.Book(setup, batch.funds, trace=True)
    new = Personal(setup, batch.funds, trace=True)
    for i, day in enumerate(DAYS):
        for book in ((new, old) if i % 2 else (old, new)):
            book.step(batch.day(day), {"blend": [] if i else PICKS})
    original = old.outcome(DAYS)
    result = new.outcome(DAYS)
    assert account.replay.digest(original) == LEGACY[stress][supplemental]
    assert original["fees"]["commission"] == 20 and result["fees"]["commission"] == 3
    assert original["friction"]-result["friction"] == 17
    assert result["final"] == original["final"]+17 == result["cash"]
    assert result["tax"] == 10 and result["stock_gross"] == 50
    assert result["audit"]["minimum_charged"] == result["trades"] == 4
    assert result["audit"]["reject_limit_down"] == 1 and new.fills[-1][-1]
    assert result["final"] == D(50000)+result["stock_pnl"]+result["fund_pnl"]
    for _, day, s, qty, _, price, cost, net, *_ in new.fills:
        side = "buy" if qty > 0 else "sell"
        q = PERSONAL[stress].quote(orders.asset(s), day, side, price, abs(qty))
        assert (q.total_cost, q.cash_change) == (cost, net)
