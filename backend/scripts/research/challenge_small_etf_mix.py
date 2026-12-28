"""Predeclared ETF comparisons, with rolling risk and a cash shadow of actual equity trades."""

import json
from collections import Counter
from datetime import date
from decimal import Decimal as D
from statistics import mean, median

from scripts.research import (
    small_etf_account as book,
    small_etf_market as m,
    small_stock_account as stock,
)

STARTS = {"extended": date(2013, 10, 30), "matched": m.MATCHED}
PROOF = {
    "calendar_sha256": "e2ab5ae9154f98c1c3a06f3fd9adb43b51dea47a720ed89009c53ca8c74c1946",
    "income_sha256": "67054e1fd6c3b3b8100f4c8a3e3d98ccc494683190717091b3cb6ecd3bcc3cca",
    "inverse_sha256": "9c7133e30c7a96faa3039314dd7e31a076af57e0653f681e18a78747bceaf1a2",
}
WINDOW = 756
MAIN, BASE, SHADOW = "equal", "equity75", "shadow"
NAMES = (*m.RULES, SHADOW)


def registered():
    data = m.verified()
    weights = m.inverse_risk(data)
    evidence = m.summary(data, weights)
    if (
        any(evidence[k] != v for k, v in PROOF.items())
        or evidence["first"] != STARTS["extended"] or len(weights) != 3177
        or len(data.days)-data.days.index(STARTS["matched"]) != 2185
        or m.CASH != 50000 or m.LOT != 100 or m.INTERVAL != 20
        or book.RATE != D(".00015") or book.MINIMUM != 5
        or book.MODES != {"base": (15, 0), "stress": (50, 0), "delay": (50, 3)}
        or m.FIXED != {
            k: tuple(D(w)/100 for w in v) for k, v in {
                "equity75": (75, 0, 0), "equity50": (50, 0, 0), "equity25": (25, 0, 0),
                "no_gold": (25, 25, 0), "no_bond": (25, 0, 25), "equal": (25, 25, 25),
            }.items()
        }
    ):
        raise ValueError("changed pre-registered ETF evidence or settings")
    return data, weights, evidence


def windows(length):
    stop = length-WINDOW
    if stop < 0:
        raise ValueError("too few daily returns")
    return sorted({*range(0, stop+1, m.INTERVAL), stop})


def rolling(levels):
    """Each slice includes its opening NAV and exactly WINDOW daily close-to-close changes."""
    if min(levels) <= 0:
        raise ValueError("nonpositive account")
    out = []
    for i in windows(len(levels)-1):
        top = levels[i]
        drawdown = D()
        for close in levels[i+1:i+WINDOW+1]:
            if close >= top:
                top = close
            else:
                loss = close/top-1
                if loss < drawdown:
                    drawdown = loss
        out.append((levels[i+WINDOW]/levels[i]-1, drawdown))
    return out


def rolling_summary(series):
    net, dd = zip(*series, strict=True)
    return dict(
        count=len(net), positive=sum(v > 0 for v in net),
        min_total=min(net), median_total=median(net), max_total=max(net),
        median_dd=median(dd), worst_dd=min(dd), last_total=net[-1], last_dd=dd[-1],
        worst_net_index=net.index(min(net)), worst_dd_index=dd.index(min(dd)),
    )


def paired(first, second):
    if len(first) != len(second) or not first:
        raise ValueError("incompatible windows")
    gain, safer = zip(*[
        (x-v, y-w) for (x, y), (v, w) in zip(first, second, strict=True)
    ], strict=True)
    return dict(
        count=len(gain), higher=sum(x > 0 for x in gain), shallower=sum(x > 0 for x in safer),
        both=sum(x > 0 and y > 0 for x, y in zip(gain, safer, strict=True)),
        median_net=median(gain), median_dd=median(safer),
    )


def ends(days):
    return [
        i for i, d in enumerate(days)
        if i+1 == len(days) or (d.year, d.month) != (days[i+1].year, days[i+1].month)
    ]


def account(points, legs, keep_months):
    values = [p.total_equity for p in points]
    totals = Counter()
    for leg in legs.values():
        totals.update(leg)
    if (
        totals["pnl"]+m.CASH != values[-1]
        or min(p.cash for p in points) < 0 or min(values) <= 0
    ):
        raise ValueError("unreconciled or unfunded account")
    costs = totals["commission"]+totals["impact"]
    metrics = dict(
        final=values[-1], total=values[-1]/m.CASH-1,
        trades=totals["buy"]+totals["sell"], minimum=totals["minimum"],
        commission=totals["commission"], impact=totals["impact"], friction=costs,
        exposure=mean(p.market_value/p.total_equity for p in points),
        flat_days=sum(not p.market_value for p in points),
        min_cash=min(p.cash for p in points), turnover=totals["notional"]/mean(values),
        legs=legs, equity_sha256=m.replay.digest(values),
        **stock.drawdown_path(points, m.CASH),
    )
    if keep_months:
        metrics["month_ends"] = [values[i] for i in ends([p.trade_date for p in points])]
    roll = rolling([m.CASH, *values])
    metrics["rolling"] = rolling_summary(roll)
    return metrics, roll


def audit(t, result, stats):
    totals = Counter()
    for leg in stats["legs"].values():
        totals.update(leg)
    events = result.execution_events
    counts = Counter(e.status for e in events)
    pending = result.closing_opening_orders[t.days[-1]]
    if (
        pending or stats["trades"] != len(result.trades)
        or totals["unfilled"] != counts["blocked_final"]+counts["superseded"]
        or totals["orders"] != totals["unfilled"]+stats["trades"]
    ):
        raise ValueError("inconsistent terminal commitments or fills")
    return dict(
        orders=totals["orders"], target_dates=len(set(x.signal_date for x in t.signals)),
        no_next_session=sum(x.signal_date == t.days[-1] for x in t.signals),
        blocked=counts["blocked_final"], retries=counts["retry_scheduled"],
        superseded=counts["superseded"], reasons=Counter(e.reason for e in events),
        signal_sha256=m.replay.digest(t.signals),
        trade_sha256=m.replay.digest(result.trades), event_sha256=m.replay.digest(events),
        locked_sha256=m.replay.digest(result.frozen_opening_orders),
        dividend_sha256=m.replay.digest(result.research_dividends),
    )


def shadow_account(points, source, keep_months):
    # Copy the actual stock trades and dividends, but use the cash shadow's own NAV.
    leg = source.copy()
    leg["exposure"] = mean(p.market_value/p.total_equity for p in points)
    stats, roll = account(points, {m.STOCK: leg}, keep_months)
    if stats["exposure"] != leg["exposure"]:
        raise ValueError("inconsistent shadow exposure")
    return stats, roll


def one(data, weights, start, offset, mode):
    results, series = {}, {}
    keep = start == m.MATCHED and mode in ("base", "delay")
    for rule in m.RULES:
        t = book.tape(data, weights, start=start, offset=offset, rule=rule, mode=mode)
        result = book.execute(t)
        legs, shadow = book.reconcile(t, result, shadow=rule == MAIN)
        metrics, series[rule] = account(result.equity_curve, legs, keep)
        metrics["execution"] = audit(t, result, metrics)
        results[rule] = metrics
        if rule == MAIN:
            results[SHADOW], series[SHADOW] = shadow_account(shadow, legs[m.STOCK], keep)
            if metrics["final"]-results[SHADOW]["final"] != (
                legs[m.BOND]["pnl"] + legs[m.GOLD]["pnl"]
            ):
                raise ValueError("cash replacement difference does not equal bond and gold profit")
    return dict(
        accounts=results, equal_minus={n: paired(series[MAIN], series[n]) for n in NAMES
                                      if n != MAIN},
        inverse_minus_equal=paired(series["inverse"], series[MAIN]),
    )


def run():
    data, weights, evidence = registered()
    paths = {}
    for label, start in STARTS.items():
        days = data.days[data.days.index(start):]
        phases = [
            dict(
                offset=i, first=days[i],
                scenarios={mode: one(data, weights, start, i, mode) for mode in book.MODES},
            )
            for i in range(m.INTERVAL)
        ]
        paths[label] = dict(
            sessions=len(days), start=start, end=days[-1], months=[days[i] for i in ends(days)],
            windows=[(days[i], days[i+WINDOW-1]) for i in windows(len(days))],
            calendar_sha256=m.replay.digest(days), phases=phases,
        )
    return dict(
        **evidence, initial_cash=m.CASH, lot=m.LOT, fixed=m.FIXED, interval=m.INTERVAL,
        modes=book.MODES, fee_model=book.Costs.version, commission_rate=book.RATE,
        minimum_commission=book.MINIMUM, window=WINDOW, scenarios=paths,
    )


if __name__ == "__main__":
    print(json.dumps(run(), default=str, sort_keys=True, separators=(",", ":"), ensure_ascii=False))
