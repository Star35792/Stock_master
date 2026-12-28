"""Compare gate, exposure and selection effects on continuous research accounts.

Run from backend/. The benchmark series are constructed only after all targets
have been fixed. No result updates a strategy, its qualification or the market.
"""

import argparse
import json
from collections import Counter
from decimal import Decimal

import duckdb

from app.strategies import MultiFactorStrategy
from scripts.research import (
    compare_stock_candidate_risk as risk,
    compare_stock_factor_portfolios as portfolios,
    compare_stock_risk_filters as ref,
    replay_dynamic_stock_pool as replay,
)
from scripts.research.continuous_stock_replay import FEE_RATES, StockWindow, validate_windows
from scripts.research.diagnose_stock_factors import PERIODS
from scripts.research.dynamic_stock_universe import VERSION, SelectionPath, daily_ics, rank_day
from scripts.research.stock_market_alignment import load_markets
from scripts.research.stock_status_audit import ADJACENT_SCENARIO_VERSION
from scripts.research.stock_training_labels import LONG_TRAIN

SCENARIOS = (*portfolios.COSTS, "stored")
EDGES = (
    ("exit", "reduced30"), ("reduced30", "fixed"),
    ("balanced30", "balanced"), ("balanced", "fixed"),
    ("reduced30", "normal"), ("normal", "guard"), ("guard", "trend"),
    ("reduced30", "breadth"), ("reduced30", "keep40"),
    ("long_group", "long_sh_sz"),
)


def fixed_paths(con, windows):
    """BALANCED with no normal-only screen, no training gate and independent exits."""
    config = windows[0].config
    strategy = MultiFactorStrategy(top_n=config["top_n"], allowed_security_types={"stock"})
    full = SelectionPath()
    controls = []
    for w in windows:
        controls.append(StockWindow(config, w.days, w.dates, list(ref.BALANCED), []))
        for day in w.dates:
            ref.append_targets(strategy, full, rank_day(con, ref.BALANCED, day, strategy))
    return {
        "balanced": (full, controls),
        "balanced30": (risk.scaled_path(full, {}, fixed=Decimal("0.3")), controls),
    }


def v2_paths(con, days, config, candidates, policy, evidence):
    """Fit all fallback paths with the same labels. Only the failed-window action differs."""
    paths = {}
    expected = None
    for choice in ("exit", "fixed", "reduced30"):
        windows, decisions, accounts = ref.make_paths(
            con, days, config, candidates, evidence, policy, choice
        )
        outcomes = [
            (row["train"], row["test"], row.get("selection_sha256"), row.get("reason"))
            for row in decisions
        ]
        if expected is not None and outcomes != expected:
            raise ValueError("gate outcome changed between fallback paths")
        expected = outcomes
        paths[choice] = accounts["plain"], windows
    for name in ("normal", "guard", "trend", "breadth", "keep40"):
        paths[name] = accounts[name], windows
    paths.update(fixed_paths(con, windows))
    return paths, decisions


def target_digest(signals):
    # Historical signal hashes include the Decimal exponent. For attribution
    # compare exact numerical weights, preserving sequence and exit orders.
    return replay.digest([
        (s.signal_date, s.symbol, s.target_weight.as_integer_ratio()) for s in signals
    ])


def compare_reports(before, after):
    """Blocked accounts have no comparable return, even if another scenario settled."""
    if "blocked" in before or "blocked" in after:
        return dict(blocked=[before.get("blocked"), after.get("blocked")])
    pairs = list(zip(before["periods"], after["periods"], strict=True))
    if not pairs or any(
        (a["start"], a["end"]) != (b["start"], b["end"]) for a, b in pairs
    ):
        raise ValueError("window boundaries differ")
    return dict(
        targets_changed=before["targets_sha256"] != after["targets_sha256"],
        trades_changed=before["trades_sha256"] != after["trades_sha256"],
        equity_changed=before["equity_sha256"] != after["equity_sha256"],
        return_delta=after["total"] - before["total"],
        drawdown_delta=after["drawdown"] - before["drawdown"],
        exposure_delta=after["average_exposure"] - before["average_exposure"],
        wins=sum(b["net_return"] > a["net_return"] for a, b in pairs),
        losses=sum(b["net_return"] < a["net_return"] for a, b in pairs),
        ties=sum(b["net_return"] == a["net_return"] for a, b in pairs),
    )


def evaluate_paths(con, days, paths, markets, scenarios=SCENARIOS):
    reports = {}
    for name, (path, windows) in paths.items():
        validate_windows(windows, days)
        reports[name] = portfolios.evaluate(
            con, path, windows, markets=markets, scenarios=scenarios,
        )
        targets = target_digest(path.signals)
        for report in reports[name].values():
            report["targets_sha256"] = targets
    return reports


def compare(con, store, period):
    history, control, days, config, candidates, daily = risk.prepare_period(con, store, period)
    test = days[LONG_TRAIN:]
    short = days[LONG_TRAIN - ref.TRAIN:]
    policy = ref.build_training_selection_policy(
        "training_ic_v2", ic_horizon=config["rebalance_interval"],
    )
    last = ref.TRAIN + (period.sessions - 1) // ref.TEST * ref.TEST
    evidence = daily_ics(con, short[0], short[last - 1], horizon=policy.ic_horizon)
    paths, decisions = v2_paths(con, short, config, candidates, policy, evidence)
    long, scope = risk.scope_paths(con, days, config, candidates, daily)
    paths["long_group"] = long["candidate"][:2]
    paths["long_sh_sz"] = long["sh_sz"][:2]
    markets = load_markets(con, test)
    reports = evaluate_paths(con, test, paths, markets)
    if control != replay.control_digest(con, history, period.end):
        raise ValueError("control changed during replay")
    if markets != load_markets(con, test):
        raise ValueError("benchmark changed during replay")
    return dict(
        history=history, control_sha256=control, sessions_sha256=replay.digest(days),
        test_sha256=replay.digest(test), policy=policy.to_snapshot(),
        execution={k: config[k] for k in (
            "initial_cash", "top_n", "rebalance_interval", "signal_lag", "lot_size",
            "portfolio_constraints", "fee_model_version", *FEE_RATES,
        )},
        markets={k: v.summary() for k, v in markets.items()},
        v2_evidence_sha256=replay.digest({k: list(v.items()) for k, v in evidence.items()}),
        v2_windows=decisions,
        v2_passed=sum(d["gate"] == "pass" for d in decisions),
        selected_counts=dict(Counter(
            k for d in decisions if d["gate"] == "pass" for k in d["factors"]
        )),
        half_budget_dates=sum(
            item["breadth_weight"] < 1 for d in decisions for item in d["decisions"]
        ),
        long_trial=risk.CANDIDATE.contract(LONG_TRAIN),
        long_windows=long["candidate"][2], long_scope=scope,
        comparisons={
            f"{right}_vs_{left}": {
                k: compare_reports(reports[left][k], reports[right][k]) for k in SCENARIOS
            } for left, right in EDGES
        },
        accounts=reports,
    )


def compact(report):
    if "blocked" in report:
        return dict(blocked=report["blocked"])
    row = {k: report[k] for k in (
        "total", "drawdown", "sharpe", "average_exposure", "two_sided_turnover",
        "trades", "equity_sha256",
    )}
    row["alignment"] = {
        name: {k: stats[k] for k in (
            "beta", "correlation", "opposite_windows", "up_windows", "losses_in_up_windows",
        )}
        for name, stats in report["alignment"].items()
    }
    return row


def replay_periods(periods, compare_period, policy, summary, omit):
    """Bind every comparison to the same verified release and research-only flags."""
    store = replay.WarmLayerStore()
    files = replay.verified_files(store, ref.RELEASE)
    results = {}
    for name in periods:
        with duckdb.connect(config={
            "threads": 4, "memory_limit": "5GB", "max_temp_directory_size": "0B",
        }) as con:
            result = compare_period(con, store, ref.PERIODS[name])
        if summary:
            result["accounts"] = {
                k: {s: compact(row) for s, row in reports.items()}
                for k, reports in result["accounts"].items()
            }
            for key in omit:
                del result[key]
        results[name] = result
    if files != replay.verified_files(store, ref.RELEASE):
        raise ValueError("warm inputs changed during replay")
    return dict(
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, unmodeled_equity_conversion=True,
        policy=policy, seed_contract_run=94, factor_version=VERSION,
        release=ref.RELEASE, market_sha256=replay.digest(files),
        status_policy=ref.STATUS_POLICY, adjacent_policy=ADJACENT_SCENARIO_VERSION,
        band_rule_version=ref.BAND_RULE_VERSION, periods=results,
    )


def run(periods=PERIODS, *, summary=False):
    return replay_periods(
        periods, compare, "gate_effects_v1", summary, ("v2_windows", "long_windows", "comparisons"),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--period", choices=PERIODS)
    parser.add_argument("--summary", action="store_true")
    args = parser.parse_args()
    print(json.dumps(run([args.period] if args.period else PERIODS, summary=args.summary),
                     sort_keys=True, default=str))
