"""Paired net replays of alternative factor weights, portfolio sizes and training targets."""

import argparse
import json
from collections import Counter, defaultdict
from copy import copy, deepcopy
from datetime import timedelta
from decimal import Decimal

import duckdb

from app.backtest.stock_scenario import UnsettledStockAction
from app.strategies import MultiFactorStrategy
from scripts.research import compare_stock_risk_filters as ref, replay_dynamic_stock_pool as replay
from scripts.research.continuous_stock_replay import FEE_RATES, StockWindow, validate_windows
from scripts.research.diagnose_stock_factors import PERIODS
from scripts.research.dynamic_stock_universe import (
    VERSION,
    SelectionPath,
    _RankBufferStrategy,
    build_history,
    rank_day,
)
from scripts.research.stock_drawdown_attribution import attribution
from scripts.research.stock_market_alignment import alignment
from scripts.research.stock_replay_batches import batched_inputs
from scripts.research.stock_status_audit import STATUS_POLICY
from scripts.research.stock_training_labels import LONG_TRAIN, SUITES, fit, training_evidence

COSTS = ("adjacent", "double", "stress")


def make_paths(con, days, length, config, candidates, evidence, trials, *, target_suffixes=None):
    target_suffixes = target_suffixes or {}
    if target_suffixes.keys() - trials.keys():
        raise ValueError("unknown account for target market filter")
    accounts = {}
    for name, trial in trials.items():
        strategy = _RankBufferStrategy if trial.buffer else MultiFactorStrategy
        accounts[name] = (
            strategy(top_n=trial.top_n, allowed_security_types={"stock"}),
            SelectionPath(rank_buffer=trial.buffer),
            [],
            [],
        )
    for i in range(length, len(days), ref.TEST):
        test = days[i : i + ref.TEST]
        dates = test[:: config["rebalance_interval"]]
        rankings = {}
        for name, trial in trials.items():
            strategy, path, windows, decisions = accounts[name]
            train = days[i - (trial.train_days or length) : i]
            specs, info = fit(candidates, evidence, train, trial)
            windows.append(StockWindow({**config, "top_n": trial.top_n}, test, dates, specs, []))
            decisions.append(dict(train=[train[0], train[-1]], test=[test[0], test[-1]], **info))
            if not specs:
                ref.exit_targets(path, test[0])
                continue
            for day in dates:
                key = (day, tuple(specs))
                if key not in rankings:
                    rankings[key] = rank_day(con, specs, day, strategy)
                ranking = rankings[key]
                # The exchange scope affects only target selection, never ICs or scores.
                eligible = None
                if name in target_suffixes:
                    allowed = target_suffixes[name]
                    eligible = {s for s in ranking.ranked if s.endswith(allowed)}
                ref.append_targets(strategy, path, ranking, eligible)
    for _, _, windows, _ in accounts.values():
        validate_windows(windows, days[length:])
    return {k: (p, w, d) for k, (_, p, w, d) in accounts.items()}


def cost_terms(config, scenario):
    if scenario == "frictionless":
        # Explicit sensitivity only. Preserve trading status, lots and cash constraints.
        return {**config, **dict.fromkeys(FEE_RATES, "0")}, Decimal(0)
    if scenario == "double":
        return {**config, **{k: str(Decimal(config[k]) * 2) for k in FEE_RATES}}, Decimal(0)
    if scenario == "stress":
        return {**config, "slippage_bps": "10"}, Decimal("0.20")
    if scenario in ("adjacent", "stored"):
        return config, Decimal(0)
    raise ValueError("unknown execution costs")


def capacity(con, trades):
    """Ex post only. Aggregate both sides before dividing by trusted daily CNY amount."""
    notional = defaultdict(Decimal)
    for t in trades:
        notional[t.symbol, t.trade_date] += t.quantity * t.fill_price
    if not notional:
        return dict(symbol_days=0, peak=None, over_one_percent=0)
    symbols, dates = zip(*notional, strict=True)
    rows = con.execute(
        """
        SELECT b.symbol,b.trade_date,b.amount FROM label_bars b
        JOIN (SELECT unnest(?) AS symbol,unnest(?) AS trade_date) t USING(symbol,trade_date)
    """,
        [list(symbols), list(dates)],
    ).fetchall()
    if (
        len(rows) != len(notional)
        or {(s, d) for s, d, _ in rows} != notional.keys()
        or any(not amount or amount <= 0 for _, _, amount in rows)
    ):
        raise ValueError("missing or ambiguous participation evidence")
    ratios = [notional[s, d] / amount for s, d, amount in rows]
    return dict(
        symbol_days=len(rows),
        peak=max(ratios),
        over_one_percent=sum(x > Decimal("0.01") for x in ratios),
    )


def _scenario_terms(config, scenarios):
    if not scenarios or len(set(scenarios)) != len(scenarios):
        raise ValueError("expected distinct execution scenarios")
    costs = {k: cost_terms(config, k) for k in scenarios}
    reports = {
        k: dict(fees={rate: terms[rate] for rate in FEE_RATES}, dividend_tax=tax)
        for k, (terms, tax) in costs.items()
    }
    return costs, reports


def _target_keys(path):
    if not path.signals or any(s.target_weight < 0 for s in path.signals):
        raise ValueError("expected nonnegative budget signals")
    keys = [(s.signal_date, s.symbol, s.target_weight > 0) for s in path.signals]
    if len({(d, s) for d, s, _ in keys}) != len(keys):
        raise ValueError("duplicate budget signal")
    return keys


def evaluate_budgets(
    con, paths, windows, *, markets, scenarios, batch_size, include_equity=False,
    measure_execution=None, signal_offset=0,
):
    """Reuse frozen input quotes only for identical ordered targets and exits.

    The lifetime of the shared object is one group on this connection. Each
    account and scenario gets its own cost terms, policy copy, engine and ledger.
    """
    if not paths or not windows:
        raise ValueError("empty budget group")
    base = next(iter(paths.values()))
    keys = _target_keys(base)
    days = [d for w in windows for d in w.days]
    config = windows[0].config
    if signal_offset:
        # All phases keep the exact same valuation windows, including initial cash.
        # A shifted first close need not fall on the first day of a window.
        stride = config["rebalance_interval"]
        if (
            not 0 < signal_offset < len(days) or stride <= 0
            or days != sorted(set(days)) or any(not w.days for w in windows)
        ):
            raise ValueError("invalid budget schedule offset")
        wanted = set(days[signal_offset::stride])
        if any(w.dates != [d for d in w.days if d in wanted] for w in windows):
            raise ValueError("shifted budget schedule does not match the declared offset")
    else:
        validate_windows(windows, days)
    dates = [d for w in windows for d in w.dates]
    if (
        list(dict.fromkeys(d for d, _, _ in keys)) != dates
        or any(_target_keys(p) != keys for p in paths.values())
    ):
        raise ValueError("budget signals or exits changed")
    if any(w.config != config for w in windows):
        raise ValueError("budget group requires a single execution contract")
    costs = {name: _scenario_terms(config, scenarios) for name in paths}
    inputs, inferred = batched_inputs(
        con, base.signals, days, Decimal(config["slippage_bps"]), batch_size,
    )
    return {
        name: _replay_scenarios(
            con, path.signals, windows, inputs, inferred, *costs[name],
            markets=markets, include_equity=include_equity, measure_execution=measure_execution,
        )
        for name, path in paths.items()
    }


def evaluate(
    con, path, windows, *, attribution_windows=None, checked_conflicts=None,
    include_legs=False, include_symbols=False, markets=None, scenarios=COSTS, batch_size=None,
    include_equity=False, measure_execution=None,
):
    if (include_legs or include_symbols) and attribution_windows is None:
        raise ValueError("exposure analysis needs a reconciled stock ledger")
    signals = path.signals
    config = windows[0].config
    costs, reports = _scenario_terms(config, scenarios)
    if "stored" in scenarios and checked_conflicts is not None:
        raise ValueError("stored bands cannot be replaced by checked conflicts")
    if not signals:
        for row in reports.values():
            row["blocked"] = "no accepted training windows"
        return reports
    days = [d for w in windows for d in w.days]
    slippage = Decimal(config["slippage_bps"])
    if batch_size is not None:
        if checked_conflicts is not None or attribution_windows is not None:
            raise ValueError("batched inputs support standard execution scenarios only")
        inputs, inferred = batched_inputs(con, signals, days, slippage, batch_size)
    else:
        inputs = replay.market_inputs(
            con, signals, days, exclude_suspended=True, defer_action_checks=True,
            audit_slippage_bps=slippage,
        )
        if inputs.audit is None:
            raise ValueError("missing status audit")
        inferred = inputs.audit.with_adjacent_closes(inputs.quotes, inputs.events, days)
    if checked_conflicts is not None:
        inferred = inferred.with_checked_conflicts(
            checked_conflicts, inputs.quotes, inputs.events, days
        )
    return _replay_scenarios(
        con, signals, windows, inputs, inferred, costs, reports,
        attribution_windows=attribution_windows, checked_conflicts=checked_conflicts,
        include_legs=include_legs, include_symbols=include_symbols, markets=markets,
        include_equity=include_equity, measure_execution=measure_execution,
    )


def _replay_scenarios(
    con, signals, windows, inputs, inferred, costs, reports, *, markets, include_equity,
    measure_execution, attribution_windows=None, checked_conflicts=None,
    include_legs=False, include_symbols=False,
):
    days = [d for w in windows for d in w.days]
    suspended_hash = replay.digest(sorted(inputs.suspended_days))
    for scenario, (terms, tax) in costs.items():
        record = reports[scenario]
        policy = copy(inputs.audit if scenario == "stored" else inferred)
        # Only the small evidence trees leave this function. Keep them independent
        # even on blocked paths. The large validated market maps stay read-only.
        policy.evidence = deepcopy(policy.evidence)
        policy.slippage = Decimal(terms["slippage_bps"]) / 10000
        record.update(suspended_days_sha256=suspended_hash, status_audit=policy.evidence)
        try:
            result = replay.replay(
                con,
                terms,
                signals,
                inputs,
                tax,
                use_plan_quantities=True,
                tradability_policy=policy,
            )
        except (UnsettledStockAction, replay.UnresolvedStockMark) as exc:
            record["blocked"] = str(exc)
            continue
        record.update(
            status_audit=policy.report(inputs.quotes, None, result),
            execution_events_sha256=replay.digest(result.execution_events),
        )
        if measure_execution is not None:
            record["execution_diagnostics"] = measure_execution(result)
        if checked_conflicts is not None:
            record["conflict_activity"] = policy.conflict_activity(result)
        if attribution_windows is not None:
            unknown = policy.unknown_targets(result)
            attempts = record["status_audit"]["blocked_attempts"].get("status:unknown", 0)
            if (
                unknown["attempts"] != attempts
                or sum(len(row["attempts"]) for row in unknown["details"]) != attempts
            ):
                raise ValueError("unreconciled unknown-status attempts")
            record["unknown_status"] = unknown
        if not result.trades:
            record.update(blocked="no fills", trades=0)
            continue
        report = replay._continuous_report(
            result,
            windows,
            inputs,
            terms=dict(
                group=scenario,
                sizing="plan_quantity",
                dividend_tax=tax,
                changed=0,
                signals_sha256=replay.digest(signals),
            ),
            missing_limits=0,
        )
        del report["changed"]
        if include_equity and scenario == "adjacent":
            report["daily_equity"] = [p.total_equity for p in result.equity_curve]
        if markets:
            report["alignment"] = {
                name: alignment(result.equity_curve, windows, series)
                for name, series in markets.items()
            }
        if attribution_windows is not None:
            analysis = attribution(
                result, inputs, tax, attribution_windows.get(scenario),
                include_legs=include_legs, include_symbols=include_symbols,
            )
            own = analysis["own"]
            if (own["net_return"] if own else Decimal()) != report["drawdown"]:
                raise ValueError("attributed interval differs from reported drawdown")
            report["attribution"] = analysis
        report.update(
            trades_sha256=replay.digest(result.trades),
            capacity=capacity(con, result.trades),
            invested_days=sum(p.market_value > 0 for p in result.equity_curve),
            average_exposure=sum(p.market_value / p.total_equity for p in result.equity_curve)
            / len(days),
        )
        record.update(report)
    return reports


def paired(reference, trial, scenario):
    a, b = reference["reports"][scenario], trial["reports"][scenario]
    if "blocked" in a or "blocked" in b:
        return {"blocked": [a.get("blocked"), b.get("blocked")]}
    wins = Counter()
    for x, y, r, s in zip(
        a["periods"], b["periods"], reference["windows"], trial["windows"], strict=True
    ):
        if not (r["test"] == s["test"] == [x["start"], x["end"]] == [y["start"], y["end"]]):
            raise ValueError("unpaired windows")
        wins[f"{r['gate']}/{s['gate']}"] += 1
        outcome = "tie"
        if y["net_return"] != x["net_return"]:
            outcome = "win" if y["net_return"] > x["net_return"] else "loss"
        wins[outcome] += 1
        if r["gate"] == s["gate"] == "pass":
            wins["both_pass_" + outcome] += 1
    return dict(
        total_delta=b["total"] - a["total"],
        drawdown_delta=b["drawdown"] - a["drawdown"],
        turnover_delta=b["two_sided_turnover"] - a["two_sided_turnover"],
        counts=dict(wins),
    )


def short_control(con, days, config, candidates, evidence):
    """Isolate the effect of a longer price warm-up before comparing training lengths."""
    sessions = days[LONG_TRAIN - ref.TRAIN :]
    control = make_paths(
        con,
        sessions,
        ref.TRAIN,
        config,
        candidates,
        evidence,
        {"plain": SUITES["portfolio"]["plain"]},
    )
    path, _, decisions = control["plain"]
    return dict(
        signals_sha256=replay.digest(path.signals),
        decisions_sha256=replay.digest(decisions),
        accepted=sum(d["gate"] == "pass" for d in decisions),
    )


def compare(con, store, period, suite):
    trials = SUITES[suite]
    long = suite != "portfolio"
    length = max(t.train_days or (LONG_TRAIN if long else ref.TRAIN) for t in trials.values())
    history = period.history - timedelta(days=270 if long else 0)
    replay.prepare_market(con, store, ref.RELEASE, history, period.end)
    identity = replay.control_digest(con, history, period.end)
    anchor = replay.reference_days(con)
    config, candidates, _ = replay.baseline(con, 94, anchor[-180:-60], anchor[-60:])
    ref.period_days(con, period)
    sessions = [r[0] for r in con.execute("SELECT trade_date FROM sessions ORDER BY 1").fetchall()]
    if len(sessions) < length + period.sessions + 60:
        raise ValueError("insufficient training history")
    days = sessions[-length - period.sessions :]
    build_history(con, break_ambiguous_actions=True, include_label_bars=True)
    evidence, counts = training_evidence(con, days, length)
    paths = make_paths(con, days, length, config, candidates, evidence, trials)
    control = (
        short_control(con, days[length - LONG_TRAIN :], config, candidates, evidence)
        if long
        else None
    )
    accounts = {}
    for name, (path, windows, decisions) in paths.items():
        accounts[name] = dict(
            trial=trials[name].contract(trials[name].train_days or length),
            windows=decisions,
            accepted=sum(w["gate"] == "pass" for w in decisions),
            signals_sha256=replay.digest(path.signals),
            reports=evaluate(con, path, windows),
        )
    baseline = "long_daily" if long else "plain"
    comparisons = {
        name: {k: paired(accounts[baseline], account, k) for k in COSTS}
        for name, account in accounts.items()
        if name != baseline
    }
    if suite == "horizon":
        comparisons["open20_vs_matched"] = {
            k: paired(accounts["matched"], accounts["open20"], k) for k in COSTS
        }
    if replay.control_digest(con, history, period.end) != identity:
        raise ValueError("changed control inputs")
    return dict(
        history=history,
        max_training_sessions=length,
        control_sha256=identity,
        sessions_sha256=replay.digest(days),
        test_sha256=replay.digest(days[length:]),
        pair_counts=counts,
        baseline=baseline,
        comparisons=comparisons,
        accounts=accounts,
        seed_selection_policy=config["selection_policy"],
        extended_history_control=control,
        constraints=config["portfolio_constraints"],
        lot_size=config["lot_size"],
    )


def compare_lengths(portfolio, horizon):
    baseline = portfolio["accounts"]["plain"]
    control = horizon["extended_history_control"]
    if portfolio["test_sha256"] != horizon["test_sha256"]:
        raise ValueError("different test calendars")
    if control["signals_sha256"] != baseline["signals_sha256"]:
        return dict(blocked="extended price history changed 120-day targets")
    extended = horizon["accounts"]["long_daily"]
    return {k: paired(baseline, extended, k) for k in COSTS}


def compact(period):
    """Keep each gate count and the three net return scenarios in a small CLI result."""
    return {
        name: dict(
            accepted=account["accepted"],
            **{
                scenario: (
                    {"blocked": row["blocked"]}
                    if "blocked" in row
                    else {
                        k: row[k]
                        for k in (
                            "total",
                            "drawdown",
                            "sharpe",
                            "average_exposure",
                            "two_sided_turnover",
                            "equity_sha256",
                        )
                    }
                )
                for scenario, row in account["reports"].items()
            },
        )
        for name, account in period["accounts"].items()
    }


def run(periods=PERIODS, suites=SUITES, *, summary=False):
    store = replay.WarmLayerStore()
    files = replay.verified_files(store, ref.RELEASE)
    reports = {}
    for label in periods:
        reports[label] = {}
        for suite in suites:
            with duckdb.connect(
                config={
                    "threads": 4,
                    "memory_limit": "5GB",
                    "max_temp_directory_size": "0B",
                }
            ) as con:
                reports[label][suite] = compare(con, store, ref.PERIODS[label], suite)
        period = reports[label]
        if "stability" in period and "horizon" in period:
            a, b = (period[s]["accounts"]["long_daily"] for s in ("horizon", "stability"))
            if a != b:
                raise ValueError("260-day control changed across research suites")
        if "portfolio" in period and ("horizon" in period or "stability" in period):
            period["long_vs_plain"] = compare_lengths(
                period["portfolio"], period.get("horizon") or period["stability"]
            )
        if summary:
            for name in suites:
                period[name] = compact(period[name])
    if replay.verified_files(store, ref.RELEASE) != files:
        raise ValueError("warm inputs changed during replay")
    return dict(
        research_only=True,
        pit_verified=False,
        tradability_verified=False,
        survivorship_bias_resolved=False,
        release=ref.RELEASE,
        market_sha256=replay.digest(files),
        factor_version=VERSION,
        status_policy=STATUS_POLICY,
        band_rule_version=ref.BAND_RULE_VERSION,
        seed_contract_run=94,
        initial_cash=replay.CAPITAL,
        periods=reports,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--period", choices=PERIODS)
    parser.add_argument("--suite", choices=SUITES)
    parser.add_argument("--summary", action="store_true")
    args = parser.parse_args()
    print(
        json.dumps(
            run(
                [args.period] if args.period else PERIODS,
                [args.suite] if args.suite else SUITES,
                summary=args.summary,
            ),
            default=str,
            allow_nan=False,
        )
    )
