"""Match the archived six independent stock windows before comparing new rankings.

Run from backend/. Every ledger restarts with the archived cash, fees and
open-price sizing convention. Stitched performance is not a continuous account.
"""

import argparse
import json
from dataclasses import asdict
from datetime import date
from decimal import Decimal

import duckdb

from scripts.research import (
    compare_stock_candidate_risk as risk,
    compare_stock_dual_rankings as dual,
    compare_stock_gate_effects as gates,
    compare_stock_risk_filters as ref,
    replay_dynamic_stock_pool as replay,
    validate_stock_continuity as study,
)
from scripts.research.continuous_stock_replay import FEE_RATES, validate_windows
from scripts.research.dynamic_stock_universe import (
    VERSION,
    SelectionPath,
    append_decisions,
    build_history,
    daily_ics,
    select_window,
)
from scripts.research.stock_training_labels import LONG_TRAIN

ACCOUNTS = ("baseline", "long", "split", "style", "style75")
BUDGET_PAIRS = {
    "baseline_full": "baseline", "split_reject30": "split", "style_reject30": "style",
}
SCENARIOS = ("legacy", "tax20", "adjacent", "stored")
TERMS = (
    "initial_cash", "top_n", "signal_lag", "rebalance_rule", "rebalance_interval", "lot_size",
    "portfolio_constraints", "fee_model_version", *FEE_RATES,
)
ARCHIVE_INPUTS = {
    "market_sha256": "1e9c1b2a1b9faf7ef1d70570bb06bdb94f4a7f8d25cf81c8cf1de2d6254f52fd",
    "control_sha256": "f05f2872f5c24ad7f194e72e62da934c2d0fa4d7a1161ab07a3264be1cd806f2",
    "evidence_sha256": "18b8a5cdd9ee74dbff2964dd0ce2fd6cd42e7b98b06d42f0361dbd7eb4bcd06c",
}
ARCHIVE_CURVES = {
    "reference": ("ca53cb3b8efe1bbe917d168986344cf4d0cd334e02fd0dddf17493722bdf1aea", 564),
    "legacy": ("cde9c119cbcc876c1ef5f62721af3d994784d16cb3cfaac7432270ab29958aab", 592),
    "tax20": ("dfc0f6ecc34834435a5d7474475058f1c383254b6738a4541c68a8325b1dbf42", 592),
}


def reset_targets(baskets, windows):
    """Rebuild exits *within* each window from the positive baskets alone."""
    dates = [d for w in windows for d in w.dates]
    if not windows or dates != sorted(set(dates)) or sorted(baskets) != dates:
        raise ValueError("reset calendar differs from the frozen decisions")
    return [
        study.continuous_path({d: baskets[d] for d in w.dates}, [w]).signals
        for w in windows
    ]


def matched_budgets(local, fits):
    """Keep the exact lists and apply v2 exposure only from each frozen training decision."""
    budgets = {}
    for w in fits:
        gate = w["secondary"]["gate"]
        if gate not in {"pass", "exit"} or not w["secondary"]["train"][1] < w["test"][0]:
            raise ValueError("unavailable reset budget")
        for row in w["decisions"]:
            day = row["day"]
            if day in budgets or not w["test"][0] <= day <= w["test"][1]:
                raise ValueError("ambiguous reset budget date")
            budgets[day] = Decimal("0.05") if gate == "pass" else Decimal("0.015")
    for key in BUDGET_PAIRS.values():
        if set(local[key]) != set(budgets):
            raise ValueError("unpaired budget dates")
        for day, positions in local[key].items():
            expected = budgets[day] if key == "baseline" else Decimal("0.05")
            if len(positions) != dual.SIZE or set(positions.values()) != {expected}:
                raise ValueError("reference weights differ from model gate")
    return {
        name: {
            day: dict.fromkeys(target, Decimal("0.05") if key == "baseline" else budgets[day])
            for day, target in local[key].items()
        }
        for name, key in BUDGET_PAIRS.items()
    }


def candidates(con, store, *, paired=False):
    period = ref.PERIODS["original"]
    start, control, days, config, specs, daily = risk.prepare_period(con, store, period)
    paths, fits, policy = dual.make_paths(con, days, config, specs, daily)
    windows = paths["split"][1]
    validate_windows(windows, days[LONG_TRAIN:])
    local = study.segment_targets(con, paths, fits, sensitivity=True)
    contracts = {k: study.account_contract(k) for k in ACCOUNTS}
    if paired:
        local.update(matched_budgets(local, fits))
        for name, source in BUDGET_PAIRS.items():
            contracts[name] = dict(
                **{k: v for k, v in contracts[source].items() if k != "rejection_multiplier"},
                rejection_multiplier=Decimal(1) if source == "baseline" else Decimal("0.3"),
                budget_gate="secondary_v2", selection_source=source,
            )
    orders = {k: reset_targets(local[k], windows) for k in contracts}
    metadata = dict(
        start=start, control_sha256=control, sessions_sha256=replay.digest(days),
        decisions_sha256=replay.digest(fits),
        continuous_targets_sha256={
            k: gates.target_digest(study.continuous_path(local[k], windows).signals)
            for k in contracts
        },
        primary=risk.CANDIDATE.contract(LONG_TRAIN), secondary=policy.to_snapshot(),
        fixed_specs=[asdict(s) for s in ref.BALANCED],
        contracts=contracts,
    )
    if replay.control_digest(con, start, period.end) != control:
        raise ValueError("training inputs changed")
    # Restore the original factor history for the archived control and
    # dynamic ranking. All reset accounts share this execution panel.
    con.execute("""
        DROP TABLE temp.panel;
        DROP TABLE temp.adjustments;
        DROP TABLE temp.label_bars;
        DROP VIEW temp.invalid_events;
    """)
    return windows, orders, metadata


def execution_terms(config):
    return {k: config[k] for k in TERMS}


def execute(con, config, signals, days):
    """Only the price-band audit or dividend tax varies within a ranking."""
    inputs = replay.market_inputs(
        con, signals, days, exclude_suspended=True,
        audit_slippage_bps=Decimal(config["slippage_bps"]),
    )
    if inputs.audit is None:
        raise ValueError("missing reset audit")
    inferred = inputs.audit.with_adjacent_closes(inputs.quotes, inputs.events, days)
    policies = {"adjacent": inferred, "stored": inputs.audit}
    results, checks = {}, {}
    for key in SCENARIOS:
        policy = policies.get(key)
        tax = Decimal("0.20") if key == "tax20" else Decimal(0)
        result = replay.replay(
            con, config, signals, inputs, tax, use_plan_quantities=False, tradability_policy=policy,
        )
        results[key] = result
        if policy is not None:
            check = policy.report(inputs.quotes, results["legacy"], result)
            checks[key] = dict(
                audit_sha256=replay.digest(check),
                **{k: check[k] for k in (
                    "baseline_restricted_fills", "blocked_attempts", "fill_band_origins",
                )},
            )
    return results, dict(
        targets_sha256=gates.target_digest(signals), signals_sha256=replay.digest(signals),
        suspended_sha256=replay.digest(sorted(inputs.suspended_days)), **checks,
    )


def stitch(results, expected_days, *, summary):
    curve = replay.combined(results)
    if len(expected_days) != len(results) * ref.TEST or list(curve.trade_dates) != expected_days:
        raise ValueError("reset calendar differs")
    for i, r in enumerate(results):
        first = r.equity_curve[0]
        if (
            [p.trade_date for p in r.equity_curve] != expected_days[i*ref.TEST:(i+1)*ref.TEST]
            or r.initial_cash != replay.CAPITAL or first.total_equity != r.initial_cash
            or first.market_value or any(t.trade_date <= first.trade_date for t in r.trades)
        ):
            raise ValueError("account reset dates or capital differ")
    out = dict(
        trades=sum(len(r.trades) for r in results),
        trades_sha256=replay.digest([r.trades for r in results]),
        execution_events_sha256=replay.digest([r.execution_events for r in results]),
        equity_sha256=replay.digest(curve.total_equity),
        trades_by_window=[len(r.trades) for r in results],
    )
    if not out["trades"]:
        return dict(**out, blocked="no fills")
    # Fills do not scale with the stitched NAV. Use raw daily equity for turnover.
    mean_equity = sum(p.total_equity for r in results for p in r.equity_curve) / len(expected_days)
    notional = sum(t.quantity * t.fill_price for r in results for t in r.trades)
    out.update(
        total=curve.total_return, annual=curve.annualized_return, drawdown=curve.maximum_drawdown,
        sharpe=curve.sharpe_ratio, two_sided_turnover=notional / mean_equity,
        explicit_fees=curve.total_commission,
        average_exposure=sum(
            p.market_value / p.total_equity for r in results for p in r.equity_curve
        ) / len(expected_days),
        periods=[r.equity_curve[-1].total_equity / r.initial_cash - 1 for r in results],
    )
    if not summary:
        out["daily_equity"] = curve.total_equity
    return out


def verify_archive(report):
    # The original inputs and three independent runs must match before
    # reporting a comparison. DB control is also checked day by day.
    if any(report[k] != v for k, v in ARCHIVE_INPUTS.items()):
        raise ValueError("archived reset inputs differ")
    for key, (digest, count) in ARCHIVE_CURVES.items():
        result = report["reference"] if key == "reference" else report["accounts"]["dynamic"][key]
        if result["equity_sha256"] != digest:
            raise ValueError("archived reset equity differs")
        if result["trades"] != count:
            raise ValueError("archived reset fills differ")


def run(*, summary=False, paired=False):
    store = replay.WarmLayerStore()
    files = replay.verified_files(store, ref.RELEASE)
    with duckdb.connect(config={
        "threads": 4, "memory_limit": "5GB", "max_temp_directory_size": "0B",
    }) as con:
        windows, orders, metadata = candidates(con, store, paired=paired)
        replay.set_market_dates(con, date(2022, 1, 1), date(2024, 4, 23))
        days = replay.reference_days(con)
        test_days = days[ref.TRAIN:]
        validate_windows(windows, test_days)
        control = replay.control_digest(con)
        build_history(con)
        evidence = daily_ics(con, days[0], days[-ref.TEST-1])
        reference, details = [], []
        groups = {k: {s: [] for s in SCENARIOS} for k in ("dynamic", *orders)}
        for i, (run_id, w) in enumerate(zip(range(89, 95), windows, strict=True)):
            train = days[i*ref.TEST:i*ref.TEST+ref.TRAIN]
            config, specs, original = replay.baseline(con, run_id, train, w.days)
            if execution_terms(config) != execution_terms(w.config):
                raise ValueError("archived fees or sizing differ from candidate")
            old = replay.replay(con, config, original, replay.market_inputs(con, original, w.days))
            replay.check_control(con, run_id, old)
            reference.append(old)
            selected = select_window(specs, evidence, train)
            reset = SelectionPath()
            append_decisions(con, selected.selected_specs, w.dates, config["top_n"], [reset])
            decisions = {"dynamic": reset.signals, **{k: v[i] for k, v in orders.items()}}
            audits = {}
            for name, signals in decisions.items():
                results, audits[name] = execute(con, config, signals, w.days)
                for scenario, account in results.items():
                    groups[name][scenario].append(account)
            details.append(dict(
                run_id=run_id, start=w.days[0], end=w.days[-1], dates=w.dates, accounts=audits,
                selection_sha256=replay.digest(selected.summary()),
            ))
        if replay.control_digest(con) != control:
            raise ValueError("reset execution control changed")
    if files != replay.verified_files(store, ref.RELEASE):
        raise ValueError("market inputs changed")
    archived = stitch(reference, test_days, summary=summary)
    accounts = {
        k: {s: stitch(v, test_days, summary=summary) for s, v in g.items()}
        for k, g in groups.items()
    }
    out = dict(
        policy="stock_reset_budgets_v1" if paired else "stock_reset_comparison_v1",
        factor_version=VERSION, release=ref.RELEASE,
        market_sha256=replay.digest(files), control_sha256=control,
        evidence_sha256=replay.digest({k: list(v.items()) for k, v in evidence.items()}),
        candidate_training=metadata, execution=execution_terms(windows[0].config),
        status_policy=ref.STATUS_POLICY, adjacent_policy=gates.ADJACENT_SCENARIO_VERSION,
        band_rule_version=ref.BAND_RULE_VERSION, use_plan_quantities=False,
        reset_each_window=True, sessions=len(test_days), calendar_sha256=replay.digest(test_days),
        windows=details, reference=archived, accounts=accounts,
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, unmodeled_equity_conversion=True,
    )
    verify_archive(out)
    if not summary:
        out["dates"] = test_days
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summary", action="store_true")
    parser.add_argument("--paired", action="store_true", help="add matched v2 budget accounts")
    args = parser.parse_args()
    print(json.dumps(run(summary=args.summary, paired=args.paired), sort_keys=True, default=str))
