"""Pair full and reduced fallback scores on shifted training and rebalance calendars."""

import argparse
import json
from collections import Counter
from dataclasses import replace
from decimal import Decimal
from statistics import median

import duckdb

from app.services.training_factor_selector import InsufficientTrainingFactors
from app.strategies import MultiFactorStrategy
from scripts.research import (
    compare_stock_factor_portfolios as portfolios,
    compare_stock_rejection_factors as study,
    compare_stock_risk_filters as ref,
    replay_dynamic_stock_pool as replay,
)
from scripts.research.continuous_stock_replay import StockWindow
from scripts.research.dynamic_stock_universe import (
    SelectionPath,
    mature_ic_days,
    rank_day,
    select_window,
)

HOLD = 20
NAMES = ("plain", "omit_volume_stability_20")


def fit(candidates, evidence, train, policy):
    mature = mature_ic_days(train, policy)
    if (
        len(train) != ref.TRAIN or policy.ic_horizon != HOLD
        or len(mature) != ref.TRAIN - HOLD or mature[-1] != train[-HOLD - 1]
        or not any(day in evidence[s.factor_name] for s in candidates for day in mature)
    ):
        raise ValueError("incomplete training evidence")
    try:
        selected = select_window(candidates, evidence, train, policy)
    except InsufficientTrainingFactors as exc:
        return None, dict(gate="rejected", reason=str(exc))
    return selected.selected_specs, dict(
        gate="pass", selection_sha256=replay.digest(selected.summary()),
    )


def build_paths(con, days, config, candidates, evidence, policy, offset):
    if (
        not 0 <= offset <= HOLD or days != sorted(set(days)) or len(days) <= ref.TRAIN + offset
        or (config["rebalance_interval"], config["top_n"], config["signal_lag"]) != (HOLD, 20, 1)
    ):
        raise ValueError("unexpected phase or timing contract")
    sessions = days[ref.TRAIN:]
    strategy = MultiFactorStrategy(top_n=20, allowed_security_types={"stock"})
    paths = {k: SelectionPath() for k in NAMES}
    decisions = []
    omitted = [
        replace(s, weight=Decimal(0)) if s.factor_name == "volume_stability_20" else s
        for s in ref.BALANCED
    ]
    for i in range(offset, len(sessions), ref.TEST):
        train = days[i:i + ref.TRAIN]
        specs, outcome = fit(candidates, evidence, train, policy)
        if train[-1] >= sessions[i]:
            raise ValueError("overlapping train/test")
        decisions.append(dict(
            first=sessions[i], train=[train[0], train[-1]],
            last_label_start=train[-HOLD - 1], **outcome,
        ))
        for day in sessions[i:i + ref.TEST:HOLD]:
            if specs is None:
                full = rank_day(con, ref.BALANCED, day, strategy)
                alternative = rank_day(con, omitted, day, strategy)
                if alternative.scores.keys() != full.scores.keys():
                    raise ValueError("changed eligible pool")
                scale = study.SCALE
            else:
                full = alternative = rank_day(con, specs, day, strategy)
                scale = Decimal(1)
            ref.append_targets(strategy, paths[NAMES[0]], full, scale=scale)
            ref.append_targets(strategy, paths[NAMES[1]], alternative, scale=scale)
    grid = sessions[offset::HOLD]
    for path in paths.values():
        if sorted({s.signal_date for s in path.signals}) != grid:
            raise ValueError("unexpected signal schedule")
    # Reporting blocks and cash prefix stay on the common grid, including a terminal signal.
    windows = []
    for start in range(0, len(sessions), ref.TEST):
        span = sessions[start:start + ref.TEST]
        windows.append(StockWindow(config, span, [d for d in span if d in grid], [], []))
    return paths, windows, decisions


def compact(report):
    keys = (
        "total", "drawdown", "sharpe", "average_exposure", "two_sided_turnover", "trades",
        "equity_sha256", "trades_sha256", "execution_events_sha256", "blocked",
    )
    audit = report["status_audit"]
    return {
        **{k: report[k] for k in keys if k in report},
        "origins": audit.get("fill_band_origins"), "audit_sha256": replay.digest(audit),
    }


def pair(con, days, config, candidates, evidence, policy, offset):
    paths, windows, decisions = build_paths(
        con, days, config, candidates, evidence, policy, offset,
    )
    accounts = {
        k: portfolios.evaluate(
            con, path, windows, scenarios=study.SCENARIOS, include_equity=True,
        ) for k, path in paths.items()
    }
    deltas = {}
    for scenario in study.SCENARIOS:
        a, b = (accounts[k][scenario] for k in NAMES)
        result = study.comparison(a, b, Decimal(config["initial_cash"]))
        deltas[scenario] = result
    sessions = days[ref.TRAIN:]
    return dict(
        offset=offset, start=sessions[offset], fits=Counter(d["gate"] for d in decisions),
        decisions_sha256=replay.digest(decisions), signal_days=len(sessions[offset::HOLD]),
        last_unexecutable=sessions[offset::HOLD][-1] == sessions[-1],
        targets_sha256={k: replay.digest(path.signals) for k, path in paths.items()},
        accounts={k: {s: compact(r) for s, r in row.items()} for k, row in accounts.items()},
        deltas=deltas,
    )


def summarize(rows, scenario):
    if [r["offset"] for r in rows] != list(range(HOLD + 1)):
        raise ValueError("require all phases and separate one-period shift")
    pairs = [r["deltas"][scenario] for r in rows[:HOLD]]
    usable = [p for p in pairs if "blocked" not in p]
    changes = [p["total_delta"] for p in usable]
    return dict(
        paired=len(usable), blocked=HOLD - len(usable), wins=sum(d > 0 for d in changes),
        ties=changes.count(0), median=median(changes) if usable else None,
        worst=min(changes, default=None), best=max(changes, default=None),
        lower_turnover=sum(p["two_sided_turnover_delta"] < 0 for p in usable),
        shallower_drawdown=sum(p["drawdown_delta"] > 0 for p in usable),
        shift_20=rows[-1]["deltas"][scenario].get("total_delta"),
    )


def compare(con, store, period):
    control, config, candidates, days, policy, evidence, _ = ref.prepare_panel(
        con, store, period, selection_policy="training_ic_v2",
        include_label_bars=True, all_refits=True,
    )
    rows = [
        pair(con, days, config, candidates, evidence, policy, offset)
        for offset in range(HOLD + 1)
    ]
    if control != replay.control_digest(con, period.history, period.end):
        raise ValueError("control changed during replay")
    return dict(
        control_sha256=control, sessions_sha256=replay.digest(days), policy=policy.to_snapshot(),
        evidence_sha256=replay.digest({k: list(v.items()) for k, v in evidence.items()}),
        execution={k: config[k] for k in (
            "initial_cash", "top_n", "rebalance_interval", "signal_lag", "lot_size",
            "portfolio_constraints", "fee_model_version", *ref.FEE_RATES,
        )},
        test=[period.start, period.end], days=period.sessions, phases=rows,
        summaries={k: summarize(rows, k) for k in study.SCENARIOS},
    )


def run(periods=study.PERIODS):
    store = replay.WarmLayerStore()
    files = replay.verified_files(store, ref.RELEASE)
    reports = {}
    for label in periods:
        with duckdb.connect(config={
            "threads": 4, "memory_limit": "5GB", "max_temp_directory_size": "0B",
        }) as con:
            reports[label] = compare(con, store, ref.PERIODS[label])
    if files != replay.verified_files(store, ref.RELEASE):
        raise ValueError("warm inputs changed during replay")
    return dict(
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, seed_contract_run=94, release=ref.RELEASE,
        market_sha256=replay.digest(files), band_rule_version=ref.BAND_RULE_VERSION,
        status_policy=ref.STATUS_POLICY, factor_version=ref.VERSION,
        block_sessions=study.BLOCK, draws=study.DRAWS, seed=study.SEED, periods=reports,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--period", choices=study.PERIODS)
    args = parser.parse_args()
    result = run([args.period] if args.period else study.PERIODS)
    print(json.dumps(
        result, default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ))
