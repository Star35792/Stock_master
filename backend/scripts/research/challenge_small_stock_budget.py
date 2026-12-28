"""Fixed close orders for unrestricted cash, breadth, stock trend and drawdown rules."""

from collections import defaultdict
from decimal import Decimal as D

from scripts.research import (
    compare_small_stock_accounts as baseline,
    compare_stock_rejection_factors as study,
    compare_stock_risk_filters as ref,
    replay_dynamic_stock_pool as replay,
    small_stock_account as small,
    small_stock_close_orders as locked,
)

REFERENCES = ("original20", "retain8")
RULES = ("fixed30", "fixed100", "breadth", "trend", "guard", "ticket")
FLOOR = D(2500)


def signal_weights(signals, dates):
    weights = {d: {} for d in dates}
    for s in signals:
        if s.signal_date not in weights:
            raise ValueError("unexpected target date")
        if s.target_weight > 0:
            daily = weights[s.signal_date]
            if s.symbol in daily:
                raise ValueError("duplicate target")
            daily[s.symbol] = s.target_weight
    return weights


def observations(con, targets):
    """The same valid two-horizon sample on each decision close. No forward prices."""
    rows = con.execute("""
        SELECT trade_date, symbol, momentum_20, momentum_60 FROM panel
        WHERE trade_date IN (SELECT unnest(?))
          AND momentum_20 IS NOT NULL AND momentum_60 IS NOT NULL
        ORDER BY trade_date,symbol
    """, [list(targets)]).fetchall()
    cross = defaultdict(dict)
    for day, symbol, near, far in rows:
        if symbol in cross[day] or not all(isinstance(x, D) and x.is_finite() for x in (near, far)):
            raise ValueError("invalid signal observation")
        cross[day][symbol] = (near > 0, far > 0)
    evidence = {}
    for d, names in targets.items():
        pool = cross[d]
        if not pool or len(names) != 8:
            raise ValueError("missing cross section or changed reference basket")
        short = sum(v[0] for v in pool.values())
        long = sum(v[1] for v in pool.values())
        evidence[d] = dict(
            day=d, covered=len(pool), positive20=short, positive60=long,
            breadth=D(short+long)/(2*len(pool)), missing=len(names.keys()-pool.keys()),
            strength={s: D(sum(pool[s]))/2 for s in names if s in pool},
            pool_sha256=replay.digest(pool),
        )
    return evidence


def schedule(rule, targets, evidence):
    if rule not in RULES or targets.keys() != evidence.keys():
        raise ValueError("unknown budget or changed timing")
    out = {}
    for d, weights in targets.items():
        row = evidence[d]
        if row["day"] != d or not 0 <= row["breadth"] <= 1:
            raise ValueError("invalid as-of breadth")
        if rule in ("fixed30", "fixed100"):
            budget = D("0.30") if rule == "fixed30" else D(1)
            out[d] = {s: budget/8 for s in weights}
        else:
            daily = out[d] = {}
            for s in weights:
                if rule != "breadth" and s not in row["strength"]:
                    continue
                factor = D(1) if rule == "breadth" else row["strength"][s]
                if not 0 <= factor <= 1:
                    raise ValueError("invalid trend score")
                target = row["breadth"]*factor/8
                if target:
                    daily[s] = target
    return out


def paired(a, b):
    if not a or not b:
        return None
    if [p.trade_date for p in a.equity_curve] != [p.trade_date for p in b.equity_curve]:
        raise ValueError("cannot compare accounts on different calendars")
    left, right = ([p.total_equity for p in r.equity_curve] for r in (a, b))
    stats = study.paired_blocks(left, right, small.CASH)
    return dict(total_delta=b.total_return-a.total_return, **stats)


def evaluate(con, paths, sessions, report):
    selected = {k: baseline.eligible_signals(paths[k].signals) for k in REFERENCES}
    filtered = {k: v[0] for k, v in selected.items()}
    dates = sorted({s.signal_date for s in paths["original20"].signals})
    schedules = {k: signal_weights(v, dates) for k, v in filtered.items()}
    observed = observations(con, schedules["retain8"])
    for rule in RULES:
        schedules[rule] = schedule(rule, schedules["retain8"], observed)
    report.update(
        observations_sha256=replay.digest(list(observed.values())),
        unresolved_trends=sum(row["missing"] for row in observed.values()),
        reference_dates=dates, exclusions={k: v[1] for k, v in selected.items()},
        accounts={}, paired={},
    )
    anchors = {}
    for name, signals in filtered.items():
        market = small.inputs_for(con, signals, sessions)
        for rule in ([name] if name == "original20" else [name, *RULES]):
            rows = report["accounts"][rule] = {}
            report["paired"][rule] = {}
            for scenario in small.SCENARIOS:
                row, result = locked.run(
                    con, sessions, market, schedules[rule], scenario,
                    guard=rule in ("guard", "ticket"), floor=FLOOR if rule == "ticket" else D(),
                )
                row["signals_sha256"] = replay.digest(list(schedules[rule].items()))
                rows[scenario] = row
                if name == "original20":
                    anchors[scenario] = result
                elif scenario == "base":
                    report["paired"][rule][scenario] = paired(anchors[scenario], result)
    return report


def compare(con, store, period, original):
    paths, days, report = baseline.prepare(con, store, period, original)
    return evaluate(con, paths, days[ref.TRAIN:], report)


def run(archive_bytes, periods=study.PERIODS):
    return baseline.run(archive_bytes, periods, experiment=compare)


if __name__ == "__main__":
    baseline.main(compare)
