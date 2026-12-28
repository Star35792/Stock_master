from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from scripts.research import small_etf_account as b, small_etf_market as m


def history():
    days = [m.START+timedelta(days=i) for i in range(87)]
    bars = {
        s: [
            SimpleNamespace(
                symbol=s, trade_date=d, security_type="etf", is_suspended=False, adjust_type="none",
                open=px, high=px, low=px, close=px, limit_down=px*D(".9"), limit_up=px*D("1.10"),
                amount=D("9000000"),
            ) for d in days
        ] for s, px in zip(m.SYMBOLS, map(D, ("4", "125", "3")), strict=True)
    }
    return m.Market(days, bars, [])


def window(data, **kwargs):
    args = dict(start=data.days[60], offset=0, rule="equal", mode="base")
    return b.tape(data, {}, **(args | kwargs))


def test_charges_apply_separately_to_each_whole_lot_execution():
    costs = b.Costs(15)
    args = dict(reference_price=D("4.001"), quantity=100, security_type="etf",
                symbol=m.STOCK, trade_date=m.START)
    for side in ("buy", "sell"):
        q = costs.apply(side=side, **args)
        assert q.fill_price == D("4.001") and q.total_fee == q.total_cost == D("5.60")
        assert q.commission == 5 and q.impact == D("0.60")
        assert q.transfer_fee == q.exchange_fee == q.stamp_duty == q.slippage_cost == 0
    q = costs.apply(side="buy", **(args | {"quantity": 10000}))
    assert (q.commission, q.impact) == (D("6.00"), D("60.02"))
    for k, bad in (("quantity", 50), ("reference_price", D("4.0001")), ("security_type", "stock")):
        with pytest.raises(ValueError):
            costs.apply(side="buy", **(args | {k: bad}))


def test_all_three_legs_and_same_equity_fills_match_individual_cash_flows():
    data = history()
    t = window(data)
    r = b.execute(t)
    legs, shadow = b.reconcile(t, r, shadow=True)
    first = [o for o in r.frozen_opening_orders if o.signal_date == t.days[0]]
    assert [o.quantity_delta for o in first] == [3100, 100, 4100]
    assert first[0].reserved_cash == D("13665.46")
    assert all(x.trade_date >= t.days[1] for x in r.trades)
    assert shadow[1].cash == D("37576.40")
    assert shadow[-1].total_equity == m.CASH+legs[m.STOCK]["pnl"]
    assert legs[m.BOND]["sub_lot_target"] == 1
    assert legs[m.BOND]["sell"] == 1
    assert legs[m.BOND]["pnl"] == D("-47.50")
    assert sum(v["pnl"] for v in legs.values()) == r.final_equity-m.CASH
    assert legs[m.GOLD]["commission"] == 5


def test_no_next_open_resizing_and_prefix_cash_matches():
    data = history()
    t = window(data)
    past = window(data, end=t.days[20])
    full, prefix = b.execute(t), b.execute(past)
    b.reconcile(past, prefix)
    assert prefix.equity_curve == full.equity_curve[:21]
    assert prefix.frozen_opening_orders == full.frozen_opening_orders
    assert prefix.closing_opening_orders[past.days[-1]]
    data.bars[m.STOCK][61].open = D("4.399")
    after = b.execute(t)
    b.reconcile(t, after)
    assert after.frozen_opening_orders[:3] == full.frozen_opening_orders[:3]
    assert after.trades[0].quantity == full.trades[0].quantity
    assert after.trades[0].cash_after < full.trades[0].cash_after


def test_opening_limit_and_pre_ex_order_outside_new_band_do_not_fill():
    data = history()
    data.actions.append(m.ResearchCashDividend(m.STOCK, *data.days[60:63], D(".1")))
    bar = data.bars[m.STOCK][61]
    bar.limit_down, bar.limit_up = D("3.510"), D("4.290")
    bar.open = D("3.90")
    data.bars[m.BOND][61].open = D("137.500")
    t = window(data)
    r = b.execute(t)
    legs, _ = b.reconcile(t, r)
    assert r.research_dividends[0].eligible_quantity == 0
    assert legs[m.STOCK]["unfilled"] == legs[m.BOND]["unfilled"] == 1
    assert all(x.symbol == m.GOLD for x in r.trades if x.trade_date == t.days[1])
    assert b.OUTSIDE in [e.reason for e in r.execution_events]


def test_dividend_registration_receivable_and_payment_after_exit():
    data = history()
    event = m.ResearchCashDividend(m.STOCK, *data.days[61:64], D(".05"))
    data.actions.extend([event, m.ResearchCashDividend(m.BOND, *data.days[59:62], D(".02"))])
    t = window(data, rule="equity25", end=data.days[64])
    t.signals.append(b.TargetWeightSignal(t.days[1], m.STOCK, D()))
    r = b.execute(t)
    legs, shadow = b.reconcile(t, r, shadow=True)
    assert [item.event for item in r.research_dividends] == [event]
    assert legs[m.STOCK]["income"] == 155
    assert r.equity_curve == shadow
    assert shadow[2].market_value == 0 and shadow[2].dividend_receivable == 155
    assert shadow[3].total_equity == shadow[2].total_equity == shadow[2].cash+155
    assert shadow[3].cash-shadow[2].cash == 155


def test_sell_waits_three_extra_openings_and_buys_cannot_spend_proceeds():
    data = history()
    t = window(data, mode="delay", rule="equity75")
    t.signals = [s for s in t.signals if s.signal_date == t.days[0]]
    t.signals += [
        b.TargetWeightSignal(t.days[2], m.STOCK, D()),
        b.TargetWeightSignal(t.days[2], m.GOLD, m.BUDGET),
    ]
    r = b.execute(t)
    legs, _ = b.reconcile(t, r)
    assert [x.trade_date for x in r.trades] == [t.days[k] for k in [1, 3, 6]]
    assert len(r.execution_events) == 3 and legs[m.GOLD]["cash_clipped"] == 1
    assert r.trades[1].quantity < 5000
    assert r.frozen_opening_orders[-1].reserved_cash <= r.equity_curve[2].cash


def test_no_unexplained_sell_delay_or_silent_retry():
    t = window(history(), mode="delay")
    r = b.execute(t)
    b.reconcile(t, r)
    assert len(r.execution_events) == 3
    with pytest.raises(ValueError):
        b.reconcile(replace(t, mode="stress"), r)
    with pytest.raises(ValueError):
        b.reconcile(t, replace(r, closing_opening_orders={}))
    with pytest.raises(ValueError):
        b.reconcile(t, replace(r, execution_events=[]))
    with pytest.raises(ValueError):
        b.reconcile(t, replace(r, trades=r.trades[:-1]))
    with pytest.raises(ValueError):
        b.reconcile(t, replace(r, execution_events=[
            replace(r.execution_events[0], next_execution_date=t.days[-1]),
            *r.execution_events[1:],
        ]))


def test_new_target_cancels_old_retries_and_lower_band_defers_sell():
    t = window(history())
    t.bars[m.BOND][21].open = t.bars[m.BOND][21].limit_down
    r = b.execute(t)
    b.reconcile(t, r)
    assert r.trades[-1].trade_date == t.days[22]
    assert r.execution_events[0].next_execution_date == t.days[22]
    t.signals.append(b.TargetWeightSignal(t.days[21], m.BOND, D(".30")))
    r2 = b.execute(t)
    b.reconcile(t, r2)
    assert r2.execution_events[-1].status == "superseded"
    assert not any(x.side == "sell" for x in r2.trades)


@pytest.mark.parametrize("field", ["cash", "fee", "quantity", "reserve", "holdings", "equity"])
def test_reconciliation_blocks_corrupt_results(field):
    t = window(history())
    r = b.execute(t)
    if field == "cash":
        r.trades[0] = replace(r.trades[0], cash_after=D(1000))
    elif field == "fee":
        r.trades[0] = replace(r.trades[0], commission=D(5))
    elif field == "quantity":
        r.trades[0] = replace(r.trades[0], quantity=3000)
    elif field == "reserve":
        first, *rest = r.frozen_opening_orders
        r = replace(r, frozen_opening_orders=(replace(first, reserved_cash=D(1)), *rest))
    elif field == "holdings":
        r.positions.pop()
    else:
        r.equity_curve[2] = replace(r.equity_curve[2], cash=D(1))
    with pytest.raises(ValueError):
        b.reconcile(t, r)
