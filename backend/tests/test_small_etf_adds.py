from collections import Counter
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from scripts.research import challenge_small_etf_adds as exp

book, m = exp.book, exp.m


def engine(bps=15):
    account = exp.FilteredEngine(initial_cash=m.CASH, lot_size=m.LOT, fee_model=book.Costs(bps))
    account.unused = Counter()
    return account


def freeze(account, held, desired, price, *, d=m.START, symbol=m.STOCK, cash=m.CASH):
    close = D(price)
    bar = SimpleNamespace(close=close, adjust_type="none", security_type="etf")
    signal = book.TargetWeightSignal(d, symbol, close*desired/m.CASH)
    order = account._freeze_opening_order(
        signal, d+timedelta(days=1), bar, m.CASH, held, cash, price_tick=book.TICK,
    )
    return order, (signal.target_weight, m.CASH, close, cash, account.fee_model.bps)


@pytest.mark.parametrize("bps", [15, 50])
@pytest.mark.parametrize("price, held, desired, delta", [
    ("33.333", 100, 200, 0), ("33.334", 100, 200, 100),
    ("3.001", 0, 100, 100), ("3", 300, 200, -100), ("3", 300, 0, -300),
    ("3", 300, 300, 0),
])
def test_unrounded_increment_before_cash_clipping_and_no_sell_veto(
    bps, price, held, desired, delta,
):
    order, args = freeze(engine(bps), held, desired, price)
    leg = exp.FilteredLeg(quantity=held)
    assert order.quantity_delta == delta
    reserve = leg.lock(order, *args)
    assert leg.stats["skipped"] == int(desired > held and not delta)
    assert (reserve > 0) == (desired > held)
    assert leg.stats["orders"] == int(delta != 0)


def test_originally_unaffordable_is_not_counted_as_a_skipped_purchase():
    for cash, quantity, skipped in [(D(200), 0, 0), (D(800), 0, 1)]:
        order, args = freeze(engine(), 100, 500, "5", cash=cash)
        leg = exp.FilteredLeg(quantity=100)
        leg.lock(order, *args)
        assert order.quantity_delta == quantity and leg.stats["skipped"] == skipped
        assert leg.stats["cash_clipped"] == 1
        assert leg.stats["unaffordable_small"] == 1-skipped
    # Requested 4,000 but affordable 500. A large request must still get that one lot.
    order, args = freeze(engine(), 100, 900, "5", cash=D(800))
    leg = exp.FilteredLeg(quantity=100)
    leg.lock(order, *args)
    assert order.quantity_delta == 100 and leg.stats["skipped"] == 0


def test_cancelled_cash_may_not_enlarge_a_later_purchase_at_that_close():
    account = engine()
    order, args = freeze(account, 100, 200, "5", cash=D(900))
    reserve = exp.FilteredLeg(quantity=100).lock(order, *args)
    assert reserve == D("555.83") and order.reserved_cash == 0
    later, _ = freeze(account, 0, 100, "4", symbol=m.GOLD, cash=D(900))
    assert not later.quantity_delta
    tomorrow, args = freeze(
        account, 0, 100, "4", symbol=m.GOLD, cash=D(900), d=m.START+timedelta(days=1),
    )
    assert tomorrow.quantity_delta == 100
    with pytest.raises(ValueError, match="reservation"):
        exp.FilteredLeg().lock(tomorrow, *args[:3], D(900)-reserve, args[4])


def sample(mode):
    days = [m.MATCHED+timedelta(days=i) for i in range(20)]
    bars = {
        s: [SimpleNamespace(
            symbol=s, trade_date=d, security_type="etf", is_suspended=False, adjust_type="none",
            open=p, close=p, limit_down=p*D(".90"), limit_up=p*D("1.10"), amount=D("5000000"),
        ) for d in days] for s, p in zip(m.SYMBOLS, map(D, ("5", "130", "2")), strict=True)
    }
    signals = [
        book.TargetWeightSignal(days[i], s, D(w))
        for i, weights in (
            (0, (".10", ".55", ".10")), (4, (".12", ".55", ".08")),
            (8, ("0", ".55", ".20")), (14, (".02", ".55", ".18")),
        )
        for s, w in zip(m.SYMBOLS, weights, strict=True)
    ]
    return book.Tape(days, days, bars, [], signals, mode)


@pytest.mark.parametrize("mode", ["base", "stress", "delay"])
def test_complete_account_reentry_replication_and_gross_attribution(mode):
    t = sample(mode)
    raw = book.execute(t, engine_type=exp.FilteredEngine)
    stock = [x for x in raw.trades if x.symbol == m.STOCK]
    assert [x.side for x in stock] == ["buy", "sell", "buy"]
    assert [x.quantity for x in stock] == [1000, 1000, 100]
    legs, _ = book.reconcile(t, raw, leg_type=exp.FilteredLeg)
    assert legs[m.STOCK]["skipped"] == 1
    full = book.execute(t)
    with pytest.raises(ValueError, match="absent"):
        book.reconcile(t, full, leg_type=exp.FilteredLeg)
    pair = exp.pair(t, exp.c.DYNAMIC, sample=True)
    assert pair["net_delta"] == pair["saved"] > 0
    assert not any(pair["holdings_delta"].values())
    assert pair["control"]["ticket"]["remaining"] == raw.equity_curve[1].cash
    with pytest.raises(ValueError, match="reproduce"):
        exp.pair(t, exp.c.DYNAMIC, expected={"trades": -1})


def test_an_all_cash_path_is_valid_and_later_prices_do_not_change_early_orders():
    t = sample("base")
    flat = replace(t, signals=[replace(s, target_weight=D()) for s in t.signals])
    pair = exp.pair(flat, exp.c.DYNAMIC, sample=True)
    assert pair["filtered"]["flat_days"] == len(t.days)
    assert pair["net_delta"] == pair["filtered"]["total"] == 0
    full = book.execute(t, engine_type=exp.FilteredEngine)
    t.bars[m.GOLD][5].open = D("2.02")
    other = book.execute(t, engine_type=exp.FilteredEngine)
    assert full.frozen_opening_orders[:6] == other.frozen_opening_orders[:6]
    assert full.equity_curve[:5] == other.equity_curve[:5]
