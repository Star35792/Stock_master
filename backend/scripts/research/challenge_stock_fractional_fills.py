"""Keep strict blocks. Estimate fractional grants only in separate research accounts."""

import argparse
import json
from copy import copy, deepcopy
from decimal import Decimal
from pathlib import Path

import duckdb

from app.backtest.stock_scenario import StockExecutionStress, UnsettledStockAction
from scripts.research import (
    challenge_stock_rejection_phases as phases,
    compare_stock_factor_portfolios as portfolios,
    compare_stock_rejection_factors as study,
    compare_stock_risk_filters as ref,
    replay_dynamic_stock_pool as replay,
)

ANCHORS = {
    "earliest": ("omit_volatility_20", "300015.SZ on 2018-05-24"),
    "bridge": ("omit_liquidity_20", "002911.SZ on 2024-04-26"),
}
CAUSE = "unresolved fractional distribution for "
COSTS = ("adjacent", "double", "stress")
MODES = ("strict", "floor", "ceil")


def replay_one(con, config, signals, inputs, inferred, scenario, mode):
    if mode not in MODES or scenario not in COSTS:
        raise ValueError("unexpected rounding or execution assumption")
    terms, tax = portfolios.cost_terms(config, scenario)
    policy = copy(inferred)
    policy.evidence = deepcopy(policy.evidence)
    policy.slippage = Decimal(terms["slippage_bps"]) / 10000
    stress = None if mode == "strict" else StockExecutionStress(fractional=mode)
    row = dict(mode=mode, dividend_tax=tax, fees={k: terms[k] for k in ref.FEE_RATES},
               adjustments=[] if stress is None else stress.adjustments)
    try:
        result = replay.replay(
            con, terms, signals, inputs, tax, use_plan_quantities=True,
            tradability_policy=policy, stress=stress,
        )
    except (UnsettledStockAction, replay.UnresolvedStockMark) as exc:
        return dict(row, blocked=str(exc), audit_sha256=replay.digest(policy.evidence))
    row.update(
        audit_sha256=replay.digest(policy.report(inputs.quotes, None, result)),
        execution_events_sha256=replay.digest(result.execution_events), trades=len(result.trades),
    )
    if not result.trades:
        return dict(row, blocked="no fills")
    curve = replay.combined([result])
    return dict(
        row, total=curve.total_return, drawdown=curve.maximum_drawdown,
        two_sided_turnover=curve.turnover_rate, equity_sha256=replay.digest(curve.total_equity),
        trades_sha256=replay.digest(result.trades),
    )


def validate_sensitivity(rows):
    strict = rows["strict"]
    if strict["mode"] != "strict" or strict["adjustments"]:
        raise ValueError("contaminated strict account")
    cause = strict.get("blocked", "")
    for mode in MODES[1:]:
        row = rows[mode]
        if row["mode"] != mode or any(
            row[k] != strict[k] for k in ("fees", "dividend_tax")
        ):
            raise ValueError("cost or rounding mismatch")
        events = row["adjustments"]
        if not cause.startswith(CAUSE):
            if {**row, "mode": "strict"} != strict:
                raise ValueError("unaffected account changed")
            continue
        if not events or cause != CAUSE + f"{events[0]['symbol']} on {events[0]['day']}":
            raise ValueError("did not reproduce first fractional event")
        for event in events:
            extra = event["held"] * event["ratio"]
            if (
                event["kind"] != "estimated_shares" or event["rounding"] != mode
                or extra != event["theoretical"] or extra <= 0
                or extra == extra.to_integral_value()
                or event["added"] != int(extra) + (mode == "ceil")
                or event["difference"] != event["added"] - extra
            ):
                raise ValueError("unreconciled fractional adjustment")
    if cause.startswith(CAUSE):
        first, second = (rows[mode]["adjustments"][0] for mode in MODES[1:])
        if any(first[k] != second[k] for k in ("held", "ratio", "theoretical")):
            raise ValueError("inconsistent pre-event holdings")


def replay_pair(con, config, sessions, paths, scenarios):
    if len(paths) != 2 or "plain" not in paths or not scenarios:
        raise ValueError("expected two accounts with a baseline")
    candidate, = paths.keys() - {"plain"}
    accounts = {}
    for name, path in paths.items():
        inputs = replay.market_inputs(
            con, path.signals, sessions, exclude_suspended=True, defer_action_checks=True,
            audit_slippage_bps=Decimal(config["slippage_bps"]),
        )
        inferred = inputs.audit.with_adjacent_closes(inputs.quotes, inputs.events, sessions)
        accounts[name] = {}
        for scenario in scenarios:
            rows = accounts[name][scenario] = {
                m: replay_one(con, config, path.signals, inputs, inferred, scenario, m)
                for m in MODES
            }
            validate_sensitivity(rows)
    deltas = {}
    for scenario in scenarios:
        deltas[scenario] = {}
        for mode in MODES:
            a, b = (accounts[name][scenario][mode] for name in ("plain", candidate))
            if "blocked" in a or "blocked" in b:
                result = dict(blocked=[a.get("blocked"), b.get("blocked")])
            else:
                result = dict(
                    total_delta=b["total"] - a["total"],
                    drawdown_delta=b["drawdown"] - a["drawdown"],
                )
            deltas[scenario][mode] = result
    return dict(
        targets_sha256={n: replay.digest(p.signals) for n, p in paths.items()},
        candidate=candidate, accounts=accounts, deltas=deltas,
    )


def affected(rows):
    """Select every pair with a strict fractional block. No return or ranking filters."""
    if [r["offset"] for r in rows] != list(range(phases.HOLD+1)):
        raise ValueError("incomplete phase report")
    result = []
    for row in rows:
        scenarios = [s for s in COSTS if any(
            row["accounts"][n][s].get("blocked", "").startswith(CAUSE) for n in phases.NAMES
        )]
        if scenarios:
            result.append((row, scenarios))
    return result


def verify_phase(case, original):
    if case["targets_sha256"] != original["targets_sha256"]:
        raise ValueError("phase targets changed")
    for name, costs in case["accounts"].items():
        for scenario, rows in costs.items():
            expected, actual = original["accounts"][name][scenario], rows["strict"]
            for field in (
                "blocked", "total", "drawdown", "two_sided_turnover", "trades", "trades_sha256",
                "execution_events_sha256", "equity_sha256", "audit_sha256",
            ):
                if expected.get(field) != json.loads(json.dumps(actual.get(field), default=str)):
                    raise ValueError(f"strict phase {field} changed")


def compare(con, store, label, original):
    period = ref.PERIODS[label]
    control, config, candidates, days, policy, evidence, _ = ref.prepare_panel(
        con, store, period, selection_policy="training_ic_v2", all_refits=original is not None,
    )
    sessions = days[ref.TRAIN:]
    result = dict(
        control_sha256=control, sessions_sha256=replay.digest(days), policy=policy.to_snapshot(),
        test=[sessions[0], sessions[-1]], phases=[],
    )
    if label in ANCHORS:
        candidate, event = ANCHORS[label]
        windows, decisions, oracle = ref.make_paths(
            con, days, config, candidates, evidence, policy, "reduced30",
        )
        paths, _ = study.factor_paths(con, windows, decisions)
        if paths["plain"].signals != oracle["plain"].signals:
            raise ValueError("baseline changed")
        case = replay_pair(
            con, config, sessions, {k: paths[k] for k in ("plain", candidate)}, COSTS,
        )
        for scenario in COSTS:
            if case["deltas"][scenario]["strict"].get("blocked") != [None, CAUSE + event]:
                raise ValueError("changed strict anchor")
        result["anchor"] = case
    if original is not None:
        if any(original[k] != result[k] for k in ("control_sha256", "sessions_sha256")):
            raise ValueError("phase inputs changed")
        for row, scenarios in affected(original["phases"]):
            offset = row["offset"]
            paths, _, _ = phases.build_paths(
                con, days, config, candidates, evidence, policy, offset,
            )
            case = replay_pair(con, config, sessions, paths, scenarios)
            verify_phase(case, row)
            result["phases"].append(dict(case, offset=offset))
    if control != replay.control_digest(con, period.history, period.end):
        raise ValueError("control inputs changed")
    return result


def run(phase_report=None):
    store = replay.WarmLayerStore()
    files = replay.verified_files(store, ref.RELEASE)
    reports = {}
    if phase_report is not None and (
        phase_report["market_sha256"] != replay.digest(files)
        or set(phase_report["periods"]) != set(study.PERIODS)
    ):
        raise ValueError("wrong phase archive")
    for label in study.PERIODS:
        original = None if phase_report is None else phase_report["periods"][label]
        selected = affected(original["phases"]) if original is not None else []
        if label not in ANCHORS and not selected:
            continue
        with duckdb.connect(config={
            "threads": 2, "memory_limit": "3GB", "max_temp_directory_size": "0B",
        }) as con:
            reports[label] = compare(con, store, label, original)
    if files != replay.verified_files(store, ref.RELEASE):
        raise ValueError("warm inputs changed")
    return dict(
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, seed_contract_run=94, release=ref.RELEASE,
        market_sha256=replay.digest(files), band_rule_version=ref.BAND_RULE_VERSION,
        status_policy=ref.STATUS_POLICY, factor_version=ref.VERSION,
        phase_digest=replay.digest(phase_report) if phase_report is not None else None,
        decline_rights=False, star_minimum=False, periods=reports,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phases", type=Path, help="Optional full 0..20 phase replay JSON")
    args = parser.parse_args()
    result = run(json.loads(args.phases.read_text(encoding="utf-8")) if args.phases else None)
    print(json.dumps(
        result, default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ))
