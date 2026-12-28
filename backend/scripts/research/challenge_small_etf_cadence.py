"""Compare declared ETF schedules, keep complete controls and reset fresh capital by cohort."""

import argparse
import json
from collections import Counter
from decimal import Decimal as D
from statistics import mean

from scripts.research import (
    challenge_small_etf_mix as mix,
    small_etf_account as book,
    small_etf_controls as c,
    small_etf_market as m,
)

PRIMARY = ("base", "delay")
SHADOW = "shadow"


def rounding(t, result):
    """Separate the intended weight from sub-lot cash at the close, before reserving buys."""
    indices = {d: i for i, d in enumerate(t.days)}
    target, rounded = Counter(), Counter()
    # A final signal with no next opening cannot initiate an order.
    grid = [x for x in t.signals if x.signal_date < t.days[-1]]
    dates = {x.signal_date for x in grid}
    if not dates or len(grid) != len(m.SYMBOLS)*len(dates):
        raise ValueError("missing review allocation")
    for x in grid:
        i = indices[x.signal_date]
        equity = result.equity_curve[i].total_equity
        lot = t.bars[x.symbol][i].close*m.LOT
        nominal = x.target_weight*equity
        dollars = (nominal//lot)*lot
        if not 0 <= nominal-dollars < lot:
            raise ValueError("invalid lot truncation")
        target[x.symbol] += x.target_weight
        rounded[x.symbol] += dollars/equity
    return {
        s: (target[s]/len(dates), rounded[s]/len(dates)) for s in m.SYMBOLS
    }


def validate_prior(t, raw, legs, expected):
    keep = t.days[0] == m.MATCHED and t.mode in PRIMARY
    control, _ = mix.account(raw.equity_curve, legs, keep)
    control["execution"] = mix.audit(t, raw, control)
    if json.loads(json.dumps(control, default=str)) != expected:
        raise ValueError("old dynamic control changed")


def compact(points, legs):
    totals = Counter()
    for leg in legs.values():
        totals.update(leg)
    levels = [x.total_equity for x in points]
    risk = mix.stock.drawdown_path(points, m.CASH)
    if (
        not levels or levels[0] != m.CASH or min(levels) <= 0
        or abs(sum(v["exposure"] for v in legs.values()) - mean(
            p.market_value/p.total_equity for p in points
        )) > D("1e-20")
        or levels[-1] != m.CASH+totals["pnl"]
    ):
        raise ValueError("inconsistent account start, exposure or P&L")
    return dict(
        total=levels[-1]/m.CASH-1, final=levels[-1], drawdown=risk["drawdown"],
        peak_loss=risk["peak_loss"], peak=risk["peak"], trough=risk["trough"],
        recovery=risk["recovery"], flat_days=sum(not p.market_value for p in points),
        exposure=totals["exposure"], turnover=totals["notional"]/mean(levels),
        trades=totals["buy"]+totals["sell"], minimum=totals["minimum"],
        commission=totals["commission"], friction=totals["commission"]+totals["impact"],
        equity_sha256=m.replay.digest(levels),
    )


def replay(t, *, prior=None, keep=False, fresh=False, isolate=False):
    raw = book.execute(t)
    legs, shadow = book.reconcile(t, raw, shadow=isolate)
    if prior is not None:
        validate_prior(t, raw, legs, prior)
    return describe(t, raw, legs, shadow, keep=keep, fresh=fresh, isolate=isolate)


def describe(t, raw, legs, shadow, *, keep, fresh, isolate):
    if raw.equity_curve[0] != book.EquitySnapshot(t.days[0], m.CASH, D(), m.CASH):
        raise ValueError("account must start without positions or receivables")
    result = compact(raw.equity_curve, legs)
    audit = mix.audit(t, raw, dict(legs=legs, trades=result["trades"]))
    # Same fills at the quoted proportional rate, rounded to cents before summing.
    # This isolates the minimum payment without pretending the orders stay affordable
    # in a full run under a different fee model.
    linear = sum((book.money(x.quantity*x.fill_price*book.RATE) for x in raw.trades), D())
    premium = result["commission"]-linear
    if not 0 <= premium <= book.MINIMUM*result["minimum"]:
        raise ValueError("impossible minimum commission premium")
    result.update(
        blocked=audit["blocked"], superseded=audit["superseded"], retries=audit["retries"],
        audit_sha256=m.replay.digest(audit), minimum_extra=premium,
    )
    if not fresh:
        result.update(
            cash_clipped=sum(leg["cash_clipped"] for leg in legs.values()),
            sub_lot=sum(leg["sub_lot_target"] for leg in legs.values()),
            exposure_by_fund={s: v["exposure"] for s, v in legs.items()},
            pnl={s: v["pnl"] for s, v in legs.items()},
            sizing=rounding(t, raw),
        )
    if keep:
        result["month_ends"] = [raw.equity_curve[i].total_equity for i in mix.ends(t.days)]
    if isolate:
        copied = legs[m.STOCK].copy()
        copied["exposure"] = mean(x.market_value/x.total_equity for x in shadow)
        result[SHADOW] = compact(shadow, {m.STOCK: copied})
    first = t.signals[0].signal_date
    first_order = [o for o in raw.frozen_opening_orders if o.signal_date == first]
    if len(first_order) != 3:
        raise ValueError("missing initial orders")
    return result, first_order


def accounts(t, weights, offset, names, *, prior=None, fresh=False):
    results, shared = {}, None
    for name in names:
        plan = c.schedule(t, weights, offset, name)
        verify = prior is not None and name == c.DYNAMIC
        keep = (
            t.days[0] == m.MATCHED and t.mode in PRIMARY and offset < c.STEP
            and not fresh and not verify
        )
        result, first = replay(
            plan, prior=prior if verify else None, keep=keep, fresh=fresh, isolate=verify,
        )
        if name in c.CORE:
            if shared is None:
                shared = first
            if shared != first:
                raise ValueError("different first orders across initial-weight controls")
        results[name] = result
    return results


def long_replay(data, weights, label, start, previous):
    tapes = {k: c.period(data, weights, start, k) for k in book.MODES}
    days = tapes["base"].days
    controls = previous["scenarios"][label]["phases"]
    rows = []
    for i in range(c.SLOW):
        names = (*c.CORE, *c.EXTRA) if i < c.STEP else c.CORE
        modes = {}
        for mode, t in tapes.items():
            prior = None
            if i < c.STEP:
                if controls[i]["offset"] != i or controls[i]["first"] != days[i].isoformat():
                    raise ValueError("misaligned initial weights")
                prior = controls[i]["scenarios"][mode]["accounts"]["inverse"]
            modes[mode] = accounts(t, weights, i, names, prior=prior)
        rows.append(dict(offset=i, first=days[i], initial=weights[days[i]], accounts=modes))
    return rows


def new_cash(data, weights, label, start, previous):
    periods = c.fresh_periods(data, start)
    dates = [[x.isoformat(), y.isoformat()] for x, y in periods]
    if dates != previous["scenarios"][label]["windows"]:
        raise ValueError("different start or end in fresh-account sample")
    rows = []
    for first, end in periods:
        modes = {}
        for mode in PRIMARY:
            t = c.period(data, weights, first, mode, end)
            if len(t.days) != mix.WINDOW or t.days[-1] != end:
                raise ValueError("incomplete fresh-account interval")
            modes[mode] = accounts(t, weights, 0, c.FRESH, fresh=True)
        rows.append(dict(first=first, end=end, accounts=modes))
    return rows


def run(*, fresh):
    data, weights, evidence, reference = c.source()
    method = new_cash if fresh else long_replay
    return dict(
        **evidence, reference_sha256=c.CHECKSUM, plan=c.EXPECTED,
        fresh_start=fresh, modes=PRIMARY if fresh else tuple(book.MODES),
        initial_cash=m.CASH, fee_model=book.Costs.version, lot=m.LOT,
        commission_rate=book.RATE, minimum_commission=book.MINIMUM,
        groups={
            label: method(data, weights, label, start, reference)
            for label, start in mix.STARTS.items()
        },
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fresh", action="store_true")
    args = parser.parse_args()
    print(json.dumps(
        run(fresh=args.fresh), default=str, ensure_ascii=False,
        sort_keys=True, separators=(",", ":"),
    ))
