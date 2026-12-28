"""Reprice frozen rankings at 50,000 CNY, then isolate universe, seats and retention."""

import argparse
import json
from dataclasses import replace
from decimal import Decimal as D
from hashlib import sha256
from pathlib import Path

import duckdb

from app.strategies import MultiFactorStrategy
from scripts.research import (
    audit_stock_rejection_top as source,
    compare_stock_rejection_factors as study,
    compare_stock_risk_filters as ref,
    replay_dynamic_stock_pool as replay,
    small_stock_account as small,
)
from scripts.research.dynamic_stock_universe import SelectionPath, _RankBufferStrategy, rank_day

ARMS = ("original20", "omit20", "main20", "main8", "retain8")
CANDIDATE = "omit_volume_stability_20"


def selections(con, windows, info):
    score = MultiFactorStrategy(top_n=20, allowed_security_types={"stock"})
    narrow = MultiFactorStrategy(top_n=8, allowed_security_types={"stock"})
    buffered = _RankBufferStrategy(top_n=8, allowed_security_types={"stock"})
    paths = {n: SelectionPath() for n in ARMS}
    checks = []
    for w, train in zip(windows, info, strict=True):
        rejected = study.rejected(train)
        scale = study.SCALE if rejected else D(1)
        if rejected and w.specs != ref.BALANCED:
            raise ValueError("unexpected fallback scores")
        short = [
            replace(s, weight=D()) if s.factor_name == "volume_stability_20" else s
            for s in w.specs
        ]
        for d in w.dates:
            full = rank_day(con, w.specs, d, score)
            trial = rank_day(con, short, d, score) if rejected else full
            if full.scores.keys() != trial.scores.keys():
                raise ValueError("changed score coverage")
            screens, digest, _ = ref.screens(con, d)
            allowed = {s for s in screens["normal"] if small.main_board(s)}
            checks.append((d, scale, digest, replay.digest(sorted(allowed))))
            ref.append_targets(score, paths["original20"], full, scale=scale)
            ref.append_targets(score, paths["omit20"], trial, scale=scale)
            ref.append_targets(score, paths["main20"], trial, allowed, scale)
            ref.append_targets(narrow, paths["main8"], trial, allowed, scale)
            ref.append_targets(buffered, paths["retain8"], trial, allowed, scale)
    return paths, replay.digest(checks)


def prepare(con, store, period, original):
    control, config, candidates, days, policy, evidence, _ = ref.prepare_panel(
        con, store, period, selection_policy="training_ic_v2",
    )
    if (
        control != original["control_sha256"] or replay.digest(days) != original["sessions_sha256"]
        or (config["top_n"], config["rebalance_interval"], config["signal_lag"]) != (20, 20, 1)
        or original["policy"] != json.loads(json.dumps(policy.to_snapshot(), default=str))
        or original["evidence_sha256"] != replay.digest({
            k: list(v.items()) for k, v in evidence.items()
        })
    ):
        raise ValueError("wrong panel or archived model")
    windows, info, _ = ref.make_paths(
        con, days, config, candidates, evidence, policy, "reduced30",
    )
    paths, status = selections(con, windows, info)
    for name, old in (("original20", "plain"), ("omit20", CANDIDATE)):
        if replay.digest(paths[name].signals) != original["targets_sha256"][old]:
            raise ValueError("archived daily signals or exits changed")
    return paths, days, dict(
        control_sha256=control, screens_sha256=status,
        start=period.start, end=period.end, sessions=period.sessions,
        targets_sha256={k: replay.digest(p.signals) for k, p in paths.items()},
    )


def eligible_signals(signals):
    """Leave non-SH/SZ slots idle. Never substitute another stock or rescale the survivors."""
    allowed, excluded = [], []
    for s in signals:
        if small.stock_board(s.symbol) in small.SUPPORTED:
            allowed.append(s)
        else:
            excluded.append(s)
    omissions = [s for s in excluded if s.target_weight > 0]
    return allowed, dict(
        excluded_targets=len(omissions), excluded_exits=len(excluded)-len(omissions),
        excluded_symbols=sorted({s.symbol for s in excluded}),
        excluded_sha256=replay.digest(excluded),
    )


def compare(con, store, period, original):
    paths, days, report = prepare(con, store, period, original)
    sessions = days[ref.TRAIN:]
    rows = report["accounts"] = {}
    for name, path in paths.items():
        signals, mask = eligible_signals(path.signals)
        market = small.inputs_for(con, signals, sessions)
        rows[name] = {}
        for scenario in small.SCENARIOS:
            row, _ = small.simulate(con, signals, sessions, market, scenario)
            rows[name][scenario] = {**row, **mask}
    return report


def run(archive_bytes, periods=study.PERIODS, *, experiment=compare):
    if sha256(archive_bytes).hexdigest() != source.ARCHIVE:
        raise ValueError("wrong frozen factor archive")
    archive = json.loads(archive_bytes)
    store = replay.WarmLayerStore()
    files = replay.verified_files(store, ref.RELEASE)
    if archive["market_sha256"] != replay.digest(files) or archive["release"] != ref.RELEASE:
        raise ValueError("unexpected warm release")
    results = {}
    for label in periods:
        period = ref.PERIODS[label]
        with duckdb.connect(config={
            "threads": 2, "memory_limit": "3GB", "max_temp_directory_size": "0B",
        }) as con:
            p = experiment(con, store, period, archive["periods"][label])
            if p["control_sha256"] != replay.control_digest(con, period.history, period.end):
                raise ValueError("changed control data")
            results[label] = p
    if files != replay.verified_files(store, ref.RELEASE):
        raise ValueError("warm files changed")
    return dict(
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, release=ref.RELEASE, seed_contract_run=94,
        factor_version=ref.VERSION, archive_sha256=source.ARCHIVE,
        market_sha256=replay.digest(files),
        initial_cash=small.CASH, commission_rate=small.RATE, minimum_commission=small.MINIMUM,
        fee_model=small.Costs.version, constraints=small.SETTINGS, lot=small.LOT,
        status_policy=ref.STATUS_POLICY, band_rule_version=ref.BAND_RULE_VERSION, periods=results,
    )


def main(experiment=compare):
    parser = argparse.ArgumentParser(description=experiment.__module__)
    parser.add_argument("--factors", type=Path, required=True)
    parser.add_argument("--period", choices=study.PERIODS)
    args = parser.parse_args()
    result = run(
        args.factors.read_bytes(), [args.period] if args.period else study.PERIODS,
        experiment=experiment,
    )
    print(json.dumps(
        result, default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ))


if __name__ == "__main__":
    main()
