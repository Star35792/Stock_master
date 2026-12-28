"""Shift the full small-account training and order schedule. Cash is never a rejection rule."""

import argparse
import json
from decimal import Decimal as D
from hashlib import sha256
from pathlib import Path

import duckdb

from scripts.research import (
    challenge_small_stock_budget as budgets,
    challenge_stock_rejection_phases as phases,
    compare_small_stock_accounts as baseline,
    compare_stock_rejection_factors as study,
    compare_stock_risk_filters as ref,
    replay_dynamic_stock_pool as replay,
    small_stock_account as small,
    small_stock_close_orders as locked,
)

CALENDAR = "e41ca881e0c01e06b3c7d8ff5e7569adcfcf4eb40b3115d067f7046380f08e77"
ORDERS = "831e145353b1d86d3a6d9b7b4e30386d84129d521e2de6d43bc2465afc22daf2"
SCENARIOS = ("base", "stress", "stored")
WEIGHTS = {"fixed30": D("0.30"), "fixed50": D("0.50"), "fixed100": D(1)}
GUARDED = {"guard20": "original20", "guard8": "retain8", "adaptive": "fixed100"}
PAIRS = (
    ("original20", "guard20"), ("retain8", "guard8"), ("fixed100", "adaptive"),
    ("original20", "adaptive"), ("fixed30", "adaptive"), ("fixed50", "adaptive"),
    ("retain8", "adaptive"), ("original20", "fixed50"),
)


def read_archive(data, expected):
    if sha256(data).hexdigest() != expected:
        raise ValueError("unrecognized replay evidence")
    return json.loads(data)


def selections(con, args, previous):
    config, candidates, days, policy, evidence = args
    offset = previous["offset"]
    dates = days[ref.TRAIN:]
    decisions, windows, info = [], [], []
    for i in range(offset, len(dates), ref.TEST):
        train = days[i:i + ref.TRAIN]
        if train[-1] >= dates[i]:
            raise ValueError("overlapping training or missing sessions")
        specs, outcome = phases.fit(candidates, evidence, train, policy)
        decisions.append(dict(
            first=dates[i], train=[train[0], train[-1]], last_label_start=train[-21], **outcome,
        ))
        span = dates[i:i+ref.TEST]
        windows.append(phases.StockWindow(
            config, span, span[::phases.HOLD], ref.BALANCED if specs is None else specs, [],
        ))
        info.append(dict(gate="fallback_reduced30" if specs is None else "pass"))
    paths, screens = baseline.selections(con, windows, info)
    anchors = {"plain": "original20", baseline.CANDIDATE: "omit20"}
    if (
        previous["decisions_sha256"] != replay.digest(decisions)
        or previous["targets_sha256"] != {
            name: replay.digest(paths[key].signals) for name, key in anchors.items()
        }
        or any(
            sorted({s.signal_date for s in p.signals}) != dates[offset::phases.HOLD]
            for p in paths.values()
        )
    ):
        raise ValueError("changed model or shifted target population")
    return paths, screens


def schedules(paths, days):
    plans, names, excluded = {}, {}, {}
    for name in budgets.REFERENCES:
        signals, excluded[name] = baseline.eligible_signals(paths[name].signals)
        names[name] = signals
        plans[name] = budgets.signal_weights(signals, days)
    if not all(len(row) == 8 for row in plans["retain8"].values()):
        raise ValueError("incomplete candidate list")
    for name, target in WEIGHTS.items():
        plans[name] = {d: dict.fromkeys(row, target/8) for d, row in plans["retain8"].items()}
    return names, plans, excluded


def reduced(row):
    keys = (
        "blocked", "trades_before_block", "all_cash", "total", "drawdown", "trades", "turnover",
        "flat_days", "average_names", "exposure", "mean_budget", "zero_budget", "peak_loss",
        "decline_sessions", "unresolved_sessions", "recovery_sessions", "origins", "pending",
        "orders_sha256", "trades_sha256", "equity_sha256", "decisions_sha256",
    )
    keep = {k: row[k] for k in keys if k in row}
    if "costs" in row:
        keep.update(
            friction=row["costs"]["friction"], commission=row["costs"]["commission"],
            minimum_count=row["costs"]["minimum_count"], reasons=row["reasons"],
        )
    return keep


def verify_anchor(row, expected, weights_sha256):
    # Include order hashes, status rejections, cents, corporate events and full equity.
    observed = dict(row, signals_sha256=weights_sha256)
    if json.loads(json.dumps(observed, default=str)) != expected:
        raise ValueError("original close-order account changed")


def compare_daily(left, right):
    if left is None or right is None:
        return None
    if [p.trade_date for p in left.equity_curve] != [p.trade_date for p in right.equity_curve]:
        raise ValueError("calendar mismatch")
    previous, changes = D(1), []
    for a, b in zip(left.equity_curve, right.equity_curve, strict=True):
        ratio = b.total_equity / a.total_equity
        changes.append(ratio / previous)
        previous = ratio
    adjusted = previous
    for factor in sorted(changes, reverse=True)[:3]:
        adjusted /= factor
    return dict(relative=previous-1, without_best_three=adjusted-1)


def evaluate(con, paths, days, offset, anchor):
    grid = days[offset::phases.HOLD]
    names, plans, exclusions = schedules(paths, grid)
    hashes = {k: replay.digest(list(x.items())) for k, x in plans.items()}
    accounts, comparisons = {}, {}
    results = {s: {} for s in SCENARIOS}
    for name, signals in names.items():
        market = small.inputs_for(con, signals, days)
        for key in (*plans, *GUARDED):
            parent = GUARDED.get(key, key)
            if (parent == "original20") != (name == "original20"):
                continue
            rows = accounts[key] = {}
            for mode in SCENARIOS:
                row, result = locked.run(
                    con, days, market, plans[parent], mode, guard=key in GUARDED,
                )
                if offset == 0 and key in anchor:
                    verify_anchor(row, anchor[key][mode], hashes[parent])
                rows[mode] = reduced(row)
                results[mode][key] = result
    for mode, curves in results.items():
        comparisons[mode] = {
            f"{a}_to_{b}": compare_daily(curves[a], curves[b]) for a, b in PAIRS
        }
    return dict(
        offset=offset, first=grid[0], decisions=len(grid), terminal_signal=grid[-1] == days[-1],
        exclusions=exclusions, weights_sha256=hashes,
        accounts=accounts, comparisons=comparisons,
    )


def compare(con, store, label, archive, anchor):
    period = ref.PERIODS[label]
    control, config, candidates, days, policy, evidence, _ = ref.prepare_panel(
        con, store, period, selection_policy="training_ic_v2", all_refits=True,
        include_label_bars=True,
    )
    if (
        control != archive["control_sha256"] or control != anchor["control_sha256"]
        or archive["sessions_sha256"] != replay.digest(days)
        or archive["policy"] != json.loads(json.dumps(policy.to_snapshot(), default=str))
        or archive["evidence_sha256"] != replay.digest({
            k: list(v.items()) for k, v in evidence.items()
        })
        or [p["offset"] for p in archive["phases"]] != list(range(phases.HOLD+1))
        or (config["top_n"], config["rebalance_interval"], config["signal_lag"]) != (20, 20, 1)
        or locked.LOSS_SCALE != D("0.10")
    ):
        raise ValueError("inconsistent historical phase or risk policy")
    rows = []
    for previous in archive["phases"]:
        paths, digest = selections(con, (config, candidates, days, policy, evidence), previous)
        if not previous["offset"] and (
            digest != anchor["screens_sha256"]
            or {k: replay.digest(p.signals) for k, p in paths.items()} != anchor["targets_sha256"]
        ):
            raise ValueError("inconsistent trading universe")
        row = evaluate(con, paths, days[ref.TRAIN:], previous["offset"], anchor["accounts"])
        rows.append(dict(row, screens_sha256=digest))
    if control != replay.control_digest(con, period.history, period.end):
        raise ValueError("control changed")
    return dict(
        start=period.start, end=period.end, sessions=period.sessions,
        control_sha256=control, phases=rows,
    )


def run(phase_bytes, order_bytes, periods=study.PERIODS):
    archive = read_archive(phase_bytes, CALENDAR)
    anchor = read_archive(order_bytes, ORDERS)
    store = replay.WarmLayerStore()
    files = replay.verified_files(store, ref.RELEASE)
    for source in (archive, anchor):
        if source["release"] != ref.RELEASE or source["market_sha256"] != replay.digest(files):
            raise ValueError("unverified market release")
    reports = {}
    for label in periods:
        with duckdb.connect(config={
            "threads": 3, "memory_limit": "4GB", "max_temp_directory_size": "0B",
        }) as con:
            reports[label] = compare(
                con, store, label, archive["periods"][label], anchor["periods"][label],
            )
    if files != replay.verified_files(store, ref.RELEASE):
        raise ValueError("changed market")
    return dict(
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, initial_cash=small.CASH,
        commission_rate=small.RATE, minimum_commission=small.MINIMUM,
        constraints=small.SETTINGS, fee_model=small.Costs.version, loss_scale=locked.LOSS_SCALE,
        phase_sha256=CALENDAR, order_sha256=ORDERS, guarded=GUARDED, fixed=WEIGHTS,
        market_sha256=replay.digest(files), release=ref.RELEASE, factor_version=ref.VERSION,
        periods=reports,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phases", type=Path, required=True)
    parser.add_argument("--orders", type=Path, required=True)
    parser.add_argument("--period", choices=study.PERIODS)
    args = parser.parse_args()
    result = run(
        args.phases.read_bytes(), args.orders.read_bytes(),
        [args.period] if args.period else study.PERIODS,
    )
    print(json.dumps(
        result, default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ))
