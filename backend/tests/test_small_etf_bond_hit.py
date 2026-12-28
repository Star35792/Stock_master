from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from scripts.research import challenge_small_etf_bond_hit as f

m, b = f.m, f.book


def market():
    days = [m.START+timedelta(days=i) for i in range(106)]
    bars = {
        s: [SimpleNamespace(trade_date=d, close=p+D(i % 2)/1000) for i, d in enumerate(days)]
        for s, p in zip(m.SYMBOLS, map(D, ("5", "100.004", "2")), strict=True)
    }
    return m.Market(days, bars, [])


def test_replaced_close_excludes_actual_prices_and_future_cash_distributions():
    data = market()
    day = data.days[80]
    a = f.scenario(data, day)
    assert a.marks[1] == D("100.005") and a.quotes[1] == D("90.005")
    assert a.quotes[0] == a.marks[0] and a.quotes[2] == a.marks[2]
    for seq in data.bars.values():
        for bar in seq[80:]:
            bar.close = D(999)
    data.actions.append(m.ResearchCashDividend(m.BOND, *data.days[79:82], D(1)))
    assert f.scenario(data, day) == a
    data.actions.append(m.ResearchCashDividend(m.STOCK, *data.days[78:81], D(".2")))
    assert f.scenario(data, day).targets != a.targets


def test_shock_recognized_before_trading_and_no_borrowing_against_bonds_or_receivable():
    engine = b.FundEngine(initial_cash=m.CASH, lot_size=m.LOT, fee_model=b.Costs(15))
    case = f.scenario(market(), m.START+timedelta(days=81))
    shares = (0, 300, 0)
    original = 300*case.marks[1]
    p = b.EquitySnapshot(case.previous, D(100), original, original+20100, D(20000))
    high = D("52000")
    a = f.impact(engine, case, p, shares, high, None)
    assert a["post"] == a["immediate"] == p.total_equity-a["loss"]
    assert a["loss"] == D(3000)
    assert a["drop"] == D(3000)/p.total_equity and a["drawdown"] == a["post"]/high-1
    x = f.impact(engine, case, p, shares, high, (D(), D(), D(".75")))
    assert x["immediate"] == a["post"] and x["due"] == D(20000)
    assert x["post"] == x["immediate"]-x["fees"] and x["fees"] == D("45.50")
    assert x["post_drawdown"] < x["drawdown"]
    assert x["fills"] == [(m.BOND, -300, case.quotes[1], x["fees"])]
    assert x["closing_cash"] == x["post"]-20000
    with pytest.raises(ValueError, match="origin"):
        f.impact(engine, case, replace(p, market_value=D(1)), shares, high, None)


def test_every_review_is_independent_and_only_due_rules_may_rebalance():
    data = market()
    days = data.days[60:]
    t = SimpleNamespace(days=days)
    points = [b.EquitySnapshot(d, m.CASH, D(), m.CASH) for d in days]
    raw = SimpleNamespace(
        equity_curve=points, positions=[], closing_opening_orders=dict.fromkeys(days, ()),
    )
    cases = {d: f.scenario(data, d) for d in days[20::20]}
    initial = m.FIXED["equal"]
    for rule in f.RULES:
        r = f.branch(t, raw, 0, rule, cases, initial)
        assert r["tests"] == 2 and r["worst_drop"]["drop"] == 0
        assert r["traded"] == (2 if rule in (f.c.DYNAMIC, f.c.STATIC, f.c.BOND) else 0)
        assert r["worst_drawdown"]["high"] == m.CASH
        assert r["worst_post"]["initial"] == m.CASH
    raw.closing_opening_orders[days[19]] = ("pending",)
    with pytest.raises(ValueError, match="pending"):
        f.branch(t, raw, 0, f.c.DYNAMIC, cases, initial)
