"""Independent hypothetical 10% treasury shocks. No market writes or synthetic price history."""

import json
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal as D
from pathlib import Path
from statistics import median
from types import SimpleNamespace

from scripts.research import (
    challenge_small_etf_cadence as cadence,
    small_etf_account as book,
    small_etf_controls as c,
    small_etf_market as m,
)

REFERENCE = "20261228-0757-etf-cad-fees.json"
IDENTITY = "b64e19b9d22ec9f33efb4e4448358bd8dcec3ea173c256236b4c40de6f8f156b"
SHOCK = D(".90")
RULES = c.FRESH


@dataclass(frozen=True)
class Scenario:
    day: date
    previous: date
    marks: tuple[D, ...]
    quotes: tuple[D, ...]
    targets: tuple[D, ...]


def tick(x):
    return x.quantize(book.TICK, rounding=ROUND_HALF_UP)


def scenario(data, day):
    pos = data.days.index(day)
    if pos < m.LOOKBACK:
        raise ValueError("missing prior treasury volatility window")
    prior = data.days[pos-m.LOOKBACK:pos]
    prices, quotes, bars = [], [], {}
    for symbol in m.SYMBOLS:
        prefix = data.bars[symbol][pos-m.LOOKBACK:pos]
        price = prefix[-1].close
        marked = tick(price*SHOCK) if symbol == m.BOND else price
        prices.append(price)
        quotes.append(marked)
        bars[symbol] = [*prefix, SimpleNamespace(trade_date=day, close=marked)]
    # No ex-date information for the replaced day is allowed.
    income = [x for x in data.actions if prior[0] < x.ex_date < day]
    inputs = m.Market([*prior, day], bars, income)
    weights = m.inverse_risk(inputs)[day]
    return Scenario(day, prior[-1], tuple(prices), tuple(quotes), weights)


def synthetic_bar(s, day, quote):
    return SimpleNamespace(
        symbol=s, trade_date=day, close=quote, open=quote, limit_down=tick(quote*D(".9")),
        limit_up=tick(quote*D("1.1")), security_type="etf", adjust_type="none", is_suspended=False,
    )


def rebalance(engine, case, holdings, aims, cash, nav):
    # Use the next day as a synthetic step label only.
    orders, available = [], cash
    next_day = case.day+timedelta(days=1)
    options = book.ResearchOpeningOrderPolicy(require_price_limits=True, price_tick=book.TICK)
    for s, price, qty, weight in zip(m.SYMBOLS, case.quotes, holdings, aims, strict=True):
        bar = synthetic_bar(s, case.day, price)
        order = engine._freeze_opening_order(
            book.TargetWeightSignal(case.day, s, weight), next_day, bar,
            nav, qty, available, price_tick=book.TICK,
        )
        book.Leg(qty).lock(order, weight, nav, price, available, 15)
        available -= order.reserved_cash
        if order.quantity_delta:
            orders.append((order, synthetic_bar(s, next_day, price)))
    total, charged, available = D(), D(), cash
    blocked, fills = Counter(), []
    for order, bar in sorted(orders, key=lambda x: (x[0].quantity_delta > 0, x[0].symbol)):
        q = order.quantity_delta
        fee, reason = engine._quote_frozen_opening_order(
            order, bar, min(cash, available) if q > 0 else cash, options,
        )
        if reason != book.rejection(bar, order, 0, 0):
            raise ValueError("unexplained synthetic execution")
        if reason:
            blocked[reason] += 1
            continue
        value = q*bar.open
        commission = max(book.MINIMUM, book.money(abs(value)*book.RATE))
        impact = book.money(abs(value)*D(".0015"))
        if fee.fill_price != bar.open or fee.total_fee != commission+impact:
            raise ValueError("inconsistent synthetic ETF costs")
        if q > 0:
            available -= value+fee.total_fee
        cash -= value+fee.total_fee
        if min(available, cash) < 0:
            raise ValueError("synthetic purchase borrowed proceeds")
        total += value
        charged += fee.total_fee
        fills.append((bar.symbol, q, bar.open, fee.total_fee))
    return cash, total, charged, blocked, fills


def impact(engine, case, point, holdings, high, aims):
    original = sum(x*q for x, q in zip(case.marks, holdings, strict=True))
    if (
        point.trade_date != case.previous or original != point.market_value
        or point.cash+original+point.dividend_receivable != point.total_equity
        or high < point.total_equity or min(holdings) < 0
        or any(q % m.LOT for q in holdings)
    ):
        raise ValueError("unreconciled shock origin")
    marked = sum(x*q for x, q in zip(case.quotes, holdings, strict=True))
    nav = point.cash+marked+point.dividend_receivable
    if aims is None:
        cash, change, fees, blocked, fills = point.cash, D(), D(), Counter(), []
    else:
        cash, change, fees, blocked, fills = rebalance(
            engine, case, holdings, aims, point.cash, nav,
        )
    after = cash+marked+change+point.dividend_receivable
    loss = point.total_equity-nav
    if nav-fees != after or loss != (case.marks[1]-case.quotes[1])*holdings[1]:
        raise ValueError("shock P&L failed to reconcile")
    return dict(
        day=case.day, previous=case.previous, treasury=holdings[1], high=high,
        initial=point.total_equity, loss=loss, immediate=nav, post=after, fees=fees,
        drawdown=nav/high-1, post_drawdown=after/high-1,
        drop=loss/point.total_equity, post_drop=(loss+fees)/point.total_equity,
        blocked=blocked, fills=fills, due=point.dividend_receivable, closing_cash=cash,
    )


def branch(t, raw, offset, name, cases, initial):
    plan = set(c.active(t.days, offset, name))
    review = set(t.days[offset+c.STEP::c.STEP])
    positions = book.group(raw.positions, "trade_date")
    engine = book.FundEngine(initial_cash=m.CASH, lot_size=m.LOT, fee_model=book.Costs(15))
    outputs, high = [], m.CASH
    for i, p in enumerate(raw.equity_curve[:-1]):
        high = max(high, p.total_equity)
        day = t.days[i+1]
        if day not in review:
            continue
        if raw.closing_opening_orders[p.trade_date]:
            raise ValueError("pending historical orders on synthetic branch")
        case = cases[day]
        goals = c.aim(name, initial, case.targets) if day in plan else None
        shares = Counter({row.symbol: row.quantity for row in positions[p.trade_date]})
        outputs.append(impact(
            engine, case, p, tuple(shares[s] for s in m.SYMBOLS), high, goals,
        ))
    if not outputs or {x["day"] for x in outputs} != review:
        raise ValueError("incomplete synthetic shock grid")
    return dict(
        tests=len(outputs), worst_drop=max(outputs, key=lambda x: x["drop"]),
        worst_post=max(outputs, key=lambda x: x["post_drop"]),
        worst_drawdown=min(outputs, key=lambda x: x["post_drawdown"]),
        median_drop=median(x["drop"] for x in outputs),
        traded=sum(bool(x["fills"]) for x in outputs),
        blocked=sum(sum(x["blocked"].values()) for x in outputs),
        audit_sha256=m.replay.digest(outputs),
    )


def run():
    data, weights, evidence, _ = c.source()
    previous = c.read_archive((Path("data/backtests")/REFERENCE).read_bytes(), IDENTITY)
    if previous["fresh_start"] or previous["plan"] != c.EXPECTED:
        raise ValueError("incorrect treasury shock control")
    grid = {d: scenario(data, d) for d in data.days[m.LOOKBACK+c.STEP:]}
    groups = {}
    for label, start in c.mix.STARTS.items():
        period = c.period(data, weights, start, "base")
        paths = []
        for i in range(c.STEP):
            tests = {}
            frozen = previous["groups"][label][i]
            if frozen["offset"] != i or frozen["first"] != period.days[i].isoformat():
                raise ValueError("inconsistent shock origin")
            for name in RULES:
                t = c.schedule(period, weights, i, name)
                raw = book.execute(t)
                legs, _ = book.reconcile(t, raw)
                want = frozen["accounts"]["base"][name]
                stats = cadence.compact(raw.equity_curve, legs)
                audit = c.mix.audit(t, raw, dict(legs=legs, trades=stats["trades"]))
                if (
                    json.loads(json.dumps(stats, default=str)) != {k: want[k] for k in stats}
                    or m.replay.digest(audit) != want["audit_sha256"]
                ):
                    raise ValueError("shock path has changed")
                tests[name] = branch(t, raw, i, name, grid, weights[t.days[i]])
            paths.append(dict(offset=i, tests=tests))
        groups[label] = paths
    return dict(
        **evidence, synthetic=True, control_sha256=IDENTITY, shock_factor=SHOCK,
        commission_rate=book.RATE, minimum_commission=book.MINIMUM, impact_bps=15,
        groups=groups,
    )


if __name__ == "__main__":
    print(json.dumps(run(), default=str, sort_keys=True, separators=(",", ":"), ensure_ascii=False))
