"""Isolate target budget, asset selection, idle cash and fill effects in five ETF books."""

import json
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal as D, localcontext
from fractions import Fraction as F
from pathlib import Path
from statistics import mean

from scripts.research import (
    challenge_small_etf_adds as fees,
    challenge_small_etf_cadence as cadence,
    small_etf_account as book,
    small_etf_controls as c,
    small_etf_flexible_targets as target,
    small_etf_market as m,
)

LEDGER = (
    "20261228-0823-etf-small-adds.json",
    "a02032e2640b2eadd7d330bafd046c99c95c11c3d2c3992a8d584876631ef5a3",
)


def cash_trace(t, raw, plans, rule):
    """Classify at opening eligibility, never using that evening's new objective."""
    active = None
    orders = book.group(raw.frozen_opening_orders, "execution_date")
    counts = Counter()
    aims = []
    for i, p in enumerate(raw.equity_curve):
        d = p.trade_date
        if orders[d]:
            if not i or [x.symbol for x in orders[d]] != list(m.SYMBOLS):
                raise ValueError("incomplete or reordered review")
            decision = t.days[i-1]
            item = plans[decision][rule]
            active = sum(item.weights)
            aims.append(active)
            equity = raw.equity_curve[i-1].total_equity
            for j, order in enumerate(orders[d]):
                lot = t.bars[order.symbol][i-1].close*m.LOT
                exact = int(F(equity)*item.exact[j]/F(lot))
                if (
                    order.signal_date != decision
                    or exact != int(equity*item.weights[j]/lot)
                ):
                    raise ValueError("weight representation altered a target lot")
        if active is None and p.market_value:
            raise ValueError("pre-existing position")
        if not p.market_value:
            key = "waiting" if active is None else "positive_flat" if active else "zero_flat"
            counts[key] += 1
        elif not active:
            counts["zero_still_held"] += 1
    if not aims or sum(counts[k] for k in ("waiting", "positive_flat", "zero_flat")) != sum(
        not p.market_value for p in raw.equity_curve
    ):
        raise ValueError("invalid observed cash days")
    return dict(
        **{k: counts[k] for k in ("waiting", "positive_flat", "zero_flat", "zero_still_held")},
        reviews=len(aims), zero_reviews=aims.count(0), full_reviews=aims.count(1),
        mean_target=mean(aims), max_exposure=max(
            p.market_value/p.total_equity for p in raw.equity_curve
        ), min_cash=min(p.cash for p in raw.equity_curve),
    )


@dataclass(frozen=True)
class Movements:
    parts: list
    price: D
    income: D
    friction: D
    final: D


def movements(t, raw):
    """Split prices at each opening, separately recognize ex-date claims and charges."""
    due, charges = Counter(), Counter()
    for item in raw.research_dividends:
        due[item.event.ex_date] += item.net
    for x in raw.trades:
        charges[x.trade_date] += x.commission
    holdings = book.group(raw.positions, "trade_date")
    assets, equity, prior = D(), m.CASH, []
    parts = []
    for i, p in enumerate(raw.equity_curve):
        d = p.trade_date

        def at_open(lots, index=i):
            return sum((t.bars[x.symbol][index].open*x.quantity for x in lots), D())

        overnight = at_open(prior) - assets
        prior = holdings[d]
        intraday_basis = at_open(prior)
        intraday = p.market_value - intraday_basis
        if p.total_equity-equity != overnight+intraday+due[d]-charges[d]:
            raise ValueError("unexplained daily cash or price P&L")
        parts.extend(((d, assets, overnight), (d, intraday_basis, intraday)))
        assets, equity = p.market_value, p.total_equity
    price = sum(x for _, _, x in parts)
    if equity != m.CASH+price+due.total()-charges.total():
        raise ValueError("unexplained cumulative P&L")
    return Movements(parts, price, due.total(), charges.total(), equity)


def common_price(new, old, *, exact):
    common = F() if exact else D()
    for (d, a, x), (e, b, y) in zip(new.parts, old.parts, strict=True):
        if d != e or min(a, b) < 0 or not a and x or not b and y:
            raise ValueError("different price intervals or uninvested P&L")
        if a and b:
            if exact:
                a, x, b, y = F(a), F(x), F(b), F(y)
            common += x-a*y/b if a <= b else b*x/a-y
    return common


def decomposition(new, old):
    """Ex post attribution in yuan. Shared market values are not tradable signals."""
    with localcontext() as ctx:
        ctx.prec = 50
        common = common_price(new, old, exact=False)
        # Exact rational fallback for cent ties, without growing a denominator
        # across thousands of sessions on paths far from that boundary.
        if abs(abs(common*100) % 1-D(".5")) <= D("1e-20"):
            precise = common_price(new, old, exact=True)
            cents = int(abs(precise)*100 + F(1, 2))
            shared = book.money(D(-cents if precise < 0 else cents)/100)
        else:
            shared = book.money(common)
    residual = new.price-old.price-shared
    income = new.income-old.income
    saving = old.friction-new.friction
    if shared+residual+income+saving != new.final-old.final:
        raise ValueError("unexplained final gap")
    return dict(equal_amount=shared, amount_gap=residual, income=income, saved=saving)


def balance_checks(raw):
    """Mark each actual close independently. No rebalance, price forecast or new trades."""
    treasury = {v.trade_date: v.market_value for v in raw.positions if v.symbol == m.BOND}
    if len(treasury) != sum(v.symbol == m.BOND for v in raw.positions):
        raise ValueError("duplicate bond state")
    minimum, peak = m.CASH, m.CASH
    max_weight = worst_treasury = worst_all = D()
    for p in raw.equity_curve:
        orders = raw.closing_opening_orders[p.trade_date]
        unspent = p.cash - sum(x.order.reserved_cash for x in orders)
        bond = treasury.get(p.trade_date, D())
        if unspent < 0 or not 0 <= bond <= p.market_value <= p.total_equity:
            raise ValueError("invalid free cash or bond value")
        minimum = min(minimum, unspent)
        peak = max(peak, p.total_equity)
        max_weight = max(max_weight, bond/p.total_equity)
        worst_treasury = max(worst_treasury, (peak-p.total_equity+bond/10)/peak)
        worst_all = max(worst_all, (peak-p.total_equity+p.market_value/10)/peak)
    return dict(
        min_after_orders=minimum, max_bond=max_weight,
        bond_haircut_dd=worst_treasury, all_haircut_dd=worst_all,
    )


def account(t, rule, plans, expected=None, *, keep=False):
    raw = book.execute(t)
    original = rule == target.ORIGINAL
    if original != (expected is not None):
        raise ValueError("missing or misplaced 75 percent control")
    isolate = original and "shadow" in expected
    legs, shadow = book.reconcile(t, raw, shadow=isolate)
    row, first = cadence.describe(
        t, raw, legs, shadow, keep=keep and not original, isolate=isolate, fresh=False,
    )
    path = cash_trace(t, raw, plans, rule)
    if original:
        row.update(
            cost_by_fund={s: v["commission"]+v["impact"] for s, v in legs.items()},
            skipped=dict.fromkeys(m.SYMBOLS, 0), rejected_small=0, skipped_value=0,
        )
        if "ticket" in expected:
            row["ticket"] = fees.ticket(t, raw, first)
        prior = {k: row[k] for k in expected}
        if json.loads(json.dumps(prior, default=str)) != expected:
            raise ValueError("75 percent controls failed to reproduce")
        row = {}  # Existing archive owns the original values, only add diagnostics.
    else:
        row.pop("sizing")
    row.update(path)
    row.update(balance_checks(raw))
    row["cash_clipped_by_fund"] = {s: v["cash_clipped"] for s, v in legs.items()}
    parts = movements(t, raw) if rule in (target.FULL, target.FLEX, target.MATCH) else None
    return row, parts


def replay(period, offset, plans, expected, keep):
    accounts, moves = {}, {}
    for name in target.RULES:
        t = target.schedule(period, plans, name, offset)
        prior = expected if name == target.ORIGINAL else None
        accounts[name], moves[name] = account(t, name, plans, prior, keep=keep)
    if accounts[target.FLEX]["mean_target"] != accounts[target.MATCH]["mean_target"]:
        raise ValueError("target weight mismatch")
    return dict(accounts=accounts, attribution={
        name: decomposition(moves[target.FLEX], moves[name])
        for name in (target.FULL, target.MATCH)
    })


def cohort(data, weights, plans, section, label, controls, prior):
    if section == "fresh":
        start = c.mix.STARTS[label]
        spans = [(a, b, 0) for a, b in c.fresh_periods(data, start)]
    else:
        start = data.days[-fees.RECENT] if section == "recent" else c.mix.STARTS[label]
        spans = [(start, m.END, i) for i in range(c.STEP)]
    rows = []
    for j, ((a, b, offset), ref) in enumerate(zip(spans, controls, strict=True)):
        first = data.days[data.days.index(a)+offset]
        if (
            ref["start"] != a.isoformat() or ref["end"] != b.isoformat()
            or ref["first"] != first.isoformat() or ref["offset"] != offset
            or (prior is not None and prior[j]["first"] != ref["first"])
        ):
            raise ValueError("changed account or first decision dates")
        modes = {}
        for mode in (book.MODES if section == "full" else cadence.PRIMARY):
            wanted = ref["accounts"][mode][c.DYNAMIC]["control"].copy()
            if prior is not None:
                previous = prior[j]["accounts"][mode][c.DYNAMIC]
                if previous.keys() & wanted.keys():
                    raise ValueError("overlapping prior evidence")
                wanted.update(previous)
            t = c.period(data, weights, a, mode, b)
            keep = section == "full" and label == "matched" and mode in cadence.PRIMARY
            modes[mode] = replay(t, offset, plans, wanted, keep)
        rows.append(dict(start=a, end=b, first=first, offset=offset, scenarios=modes))
    return rows


def run(root=Path("data/backtests")):
    data, weights, evidence, _ = c.source()
    plans = target.generate(data, weights)
    fee_book = c.read_archive((root/LEDGER[0]).read_bytes(), LEDGER[1])
    if fee_book["references"] != {k: list(v) for k, v in fees.REFERENCES.items()}:
        raise ValueError("changed fee sources")
    control = fee_book["groups"]
    groups = {}
    for section in fees.REFERENCES:
        prior = fees.load(root, section)
        groups[section] = {
            key: cohort(data, weights, plans, section, key, control[section][key], prior[key])
            for key in c.mix.STARTS
        }
    groups["recent"] = cohort(
        data, weights, plans, "recent", None, control["recent"], None,
    )
    return dict(
        **evidence, references=fees.REFERENCES, extra=LEDGER, initial_cash=m.CASH,
        lot=m.LOT, commission_rate=book.RATE, minimum_commission=book.MINIMUM, modes=book.MODES,
        target_sha256={
            k: m.replay.digest([(day, obj[k].weights) for day, obj in plans.items()])
            for k in target.RULES
        }, groups=groups,
    )


if __name__ == "__main__":
    print(json.dumps(run(), default=str, sort_keys=True, separators=(",", ":"), ensure_ascii=False))
