"""Two interleaved selection calendars, one netted cash book and a close-only control."""

import argparse
import json
from collections import Counter, defaultdict
from decimal import Decimal as D
from pathlib import Path
from statistics import mean

import duckdb

from scripts.research import (
    challenge_small_stock_drawdown as risk,
    compare_stock_rejection_factors as study,
    compare_stock_risk_filters as ref,
    replay_dynamic_stock_pool as replay,
    small_stock_account as small,
    small_stock_close_orders as locked,
)

STEP = 10
BUDGET = D("0.50")
PAIRS = (("latest", "blend"), ("projected", "blend"), ("latest", "projected"))


def prepare(con, store, label, frozen, anchor, *, on_phase=None):
    period = ref.PERIODS[label]
    control, config, candidates, days, policy, evidence, _ = ref.prepare_panel(
        con, store, period, selection_policy="training_ic_v2", all_refits=True,
        include_label_bars=True,
    )
    if (
        control != frozen["control_sha256"] or control != anchor["control_sha256"]
        or frozen["sessions_sha256"] != replay.digest(days)
        or frozen["policy"] != json.loads(json.dumps(policy.to_snapshot(), default=str))
        or frozen["evidence_sha256"] != replay.digest({
            k: list(v.items()) for k, v in evidence.items()
        })
        or [p["offset"] for p in frozen["phases"]] != list(range(21))
        or (config["top_n"], config["rebalance_interval"], config["signal_lag"]) != (20, 20, 1)
        or risk.phases.HOLD != 2*STEP
    ):
        raise ValueError("inconsistent phase archive")
    sessions = days[ref.TRAIN:]
    paths, checks = {}, []
    for prior in frozen["phases"][:2*STEP]:
        selections, screens = risk.selections(
            con, (config, candidates, days, policy, evidence), prior,
        )
        offset = prior["offset"]
        if not offset and (
            screens != anchor["screens_sha256"]
            or {k: replay.digest(p.signals) for k, p in selections.items()}
            != anchor["targets_sha256"]
        ):
            raise ValueError("original candidate list changed")
        signals = selections["retain8"].signals
        if any(not small.main_board(s.symbol) for s in signals):
            raise ValueError("unsupported security")
        paths[offset] = signals
        checks.append((offset, screens, replay.digest(signals)))
        if on_phase is not None:
            on_phase(sessions[offset::risk.phases.HOLD], selections)
    return control, sessions, paths, replay.digest(checks)


def baskets(signals, grid):
    names = {d: set() for d in grid}
    for s in signals:
        if s.signal_date not in names or s.target_weight < 0:
            raise ValueError("unexpected signal grid")
        if s.target_weight:
            if s.symbol in names[s.signal_date]:
                raise ValueError("duplicate candidate")
            names[s.signal_date].add(s.symbol)
    if not grid or any(len(row) != 8 for row in names.values()):
        raise ValueError("missing candidates on rebalance grid")
    return names


def weights(names, inputs):
    """Hold each vintage for two intervals. No backfilling before the second signal."""
    prior = set()
    latest, blend, diagnostics = {}, {}, []
    for d in sorted(names):
        new = names[d]
        prior_valid = {
            s for s in prior
            if (s, d) in inputs.quotes and (s, d) not in inputs.suspended_days
            and (s, d) not in inputs.marks and not inputs.quotes[s, d].is_suspended
            and inputs.audit.status.get((s, d)) == "normal"
        }
        combined = Counter(sorted(new)) + Counter(sorted(prior_valid))
        blend[d] = {s: BUDGET*n/16 for s, n in combined.items()}
        latest[d] = dict.fromkeys(sorted(new), sum(blend[d].values(), D())/8)
        diagnostics.append(dict(
            day=d, overlap=len(new & prior), excluded=sorted(prior-prior_valid),
            unique=len(combined), budget=sum(blend[d].values(), D()),
        ))
        prior = new
    return latest, blend, diagnostics


def projected(names, observed):
    if names.keys() != observed.keys() or any(not 0 <= w <= 1 for w in observed.values()):
        raise ValueError("missing closing projection")
    return {d: dict.fromkeys(sorted(row), observed[d]/8) for d, row in names.items()}


def effective_names(result):
    """Inverse sum of squared stock weights, conditional on having a holding."""
    totals, squares = defaultdict(D), defaultdict(D)
    for p in result.positions:
        totals[p.trade_date] += p.market_value
        squares[p.trade_date] += p.market_value**2
    return mean(totals[d]**2 / squares[d] for d in totals) if totals else None


def simulate(con, sessions, market, plans, mode, *, book_type=locked.Book):
    observations = {}
    row, result = locked.run(
        con, sessions, market, plans, mode,
        on_plan=observations.__setitem__, book_type=book_type,
    )
    compact = risk.reduced(row)
    compact.update(
        weights_sha256=replay.digest(list(plans.items())),
        projection_sha256=replay.digest(list(observations.items())),
        effective_names=effective_names(result) if result else None,
        mean_plan=mean(observations.values()) if observations else None,
    )
    return compact, result, observations


def evaluate(con, sessions, paths, offset):
    if not 0 <= offset < STEP:
        raise ValueError("do not double count interleaved schedules")
    signals = paths[offset]+paths[offset+STEP]
    names = baskets(signals, sessions[offset::STEP])
    market = small.inputs_for(con, signals, sessions)
    latest, blend, checks = weights(names, market[0])
    accounts, comparisons = {}, {}
    for mode in risk.SCENARIOS:
        records = accounts[mode] = {}
        records["latest"], a, _ = simulate(con, sessions, market, latest, mode)
        records["blend"], b, observed = simulate(con, sessions, market, blend, mode)
        # The dependent account uses the *same date's frozen orders* and never opening fills.
        if b is None:
            records["projected"], c = dict(blocked="unavailable projection source"), None
        else:
            plan = projected(names, observed)
            records["projected"], c, _ = simulate(con, sessions, market, plan, mode)
        curves = dict(latest=a, blend=b, projected=c)
        comparisons[mode] = {
            f"{x}_to_{y}": risk.compare_daily(curves[x], curves[y]) for x, y in PAIRS
        }
    return dict(
        offset=offset, partner=offset+STEP, signal_days=len(names), first=min(names),
        terminal_signal=max(names) == sessions[-1],
        checks_sha256=replay.digest(checks), old_exclusions=sum(len(t["excluded"]) for t in checks),
        overlap=sum(t["overlap"] for t in checks), potential=8*(len(names)-1),
        accounts=accounts, comparisons=comparisons,
    )


def compare(con, store, label, frozen, anchor):
    period = ref.PERIODS[label]
    control, sessions, paths, digest = prepare(con, store, label, frozen, anchor)
    rows = [evaluate(con, sessions, paths, offset) for offset in range(STEP)]
    if control != replay.control_digest(con, period.history, period.end):
        raise ValueError("control changed")
    return dict(
        start=period.start, end=period.end, sessions=len(sessions), control_sha256=control,
        baskets_sha256=digest, phases=rows,
    )


def run(phase_bytes, order_bytes, periods=study.PERIODS, *, experiment=compare):
    archive = risk.read_archive(phase_bytes, risk.CALENDAR)
    anchor = risk.read_archive(order_bytes, risk.ORDERS)
    store = replay.WarmLayerStore()
    files = replay.verified_files(store, ref.RELEASE)
    for source in (archive, anchor):
        if source["release"] != ref.RELEASE or source["market_sha256"] != replay.digest(files):
            raise ValueError("unverified market release")
    reports = {}
    for label in periods:
        with duckdb.connect(config={
            "threads": 2, "memory_limit": "3GB", "max_temp_directory_size": "0B",
        }) as con:
            reports[label] = experiment(
                con, store, label, archive["periods"][label], anchor["periods"][label],
            )
    if files != replay.verified_files(store, ref.RELEASE):
        raise ValueError("changed market")
    return dict(
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, initial_cash=small.CASH,
        commission_rate=small.RATE, minimum_commission=small.MINIMUM,
        constraints=small.SETTINGS, fee_model=small.Costs.version, step=STEP, budget=BUDGET,
        phase_sha256=risk.CALENDAR, order_sha256=risk.ORDERS,
        market_sha256=replay.digest(files), release=ref.RELEASE, factor_version=ref.VERSION,
        experiment=experiment.__name__ if experiment is not compare else "batches",
        periods=reports,
    )


def main(experiment=compare):
    parser = argparse.ArgumentParser(description=experiment.__module__)
    parser.add_argument("--phases", type=Path, required=True)
    parser.add_argument("--orders", type=Path, required=True)
    parser.add_argument("--period", choices=study.PERIODS)
    args = parser.parse_args()
    result = run(
        args.phases.read_bytes(), args.orders.read_bytes(),
        [args.period] if args.period else study.PERIODS, experiment=experiment,
    )
    print(json.dumps(
        result, default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ))


if __name__ == "__main__":
    main()
