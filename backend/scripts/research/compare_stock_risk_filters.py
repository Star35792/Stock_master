"""Paired risk screens for the dynamic stock pool. Read-only, run from backend/."""

import argparse
import json
from copy import copy
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal

import duckdb

from app.backtest import TargetWeightSignal
from app.backtest.stock_scenario import UnsettledStockAction
from app.services.training_factor_selector import InsufficientTrainingFactors
from app.strategies import FactorScoreSpec, MultiFactorStrategy
from scripts.research import replay_dynamic_stock_pool as replay
from scripts.research.continuous_stock_replay import FEE_RATES, StockWindow, validate_windows
from scripts.research.dynamic_stock_universe import (
    VERSION,
    SelectionPath,
    _RankBufferStrategy,
    build_history,
    daily_ics,
    rank_day,
    select_window,
)
from scripts.research.stock_status_audit import STATUS_POLICY, _read_status

RELEASE = "20261226-1755-delisted-daily-backfill"
POLICY = "liquidity_volatility_trend_v1"
TRAIN, TEST = 120, 60
BALANCED = [
    FactorScoreSpec("liquidity_20", VERSION),
    FactorScoreSpec("volatility_20", VERSION, higher_is_better=False),
    FactorScoreSpec("volume_stability_20", VERSION),
]


@dataclass(frozen=True)
class Period:
    history: date
    start: date
    end: date
    sessions: int


PERIODS = {
    "original": Period(date(2022, 1, 1), date(2022, 10, 31), date(2024, 4, 23), 360),
    "recent": Period(date(2025, 4, 8), date(2025, 12, 30), date(2026, 12, 25), 240),
    "bridge": Period(date(2023, 6, 1), date(2024, 4, 24), date(2025, 12, 29), 410),
    "early": Period(date(2019, 6, 1), date(2020, 5, 12), date(2022, 10, 28), 600),
    "earliest": Period(date(2016, 10, 26), date(2017, 11, 20), date(2020, 5, 11), 600),
}


def period_days(con, period):
    days = [r[0] for r in con.execute("SELECT trade_date FROM sessions ORDER BY 1").fetchall()]
    if (
        days != sorted(set(days)) or len(days) < period.sessions + TRAIN + 60
        or days[-period.sessions] != period.start or days[-1] != period.end
    ):
        raise ValueError("incomplete session grid or insufficient prehistory")
    return days[-period.sessions - TRAIN:]


def screens(con, day):
    """Cut on each metric's own full-history sample. Ties use ascending symbol."""
    rows = con.execute(
        "SELECT symbol, liquidity_20, volatility_20, momentum_60 FROM panel "
        "WHERE trade_date=? ORDER BY symbol", [day],
    ).fetchall()
    cursor = con.execute("""
        SELECT symbol, trade_date, status, source_name, batch_id
        FROM control.market.security_status_event WHERE trade_date=? ORDER BY ALL
    """, [day])
    states, evidence = _read_status(cursor, ((row[0], day) for row in rows))
    normal = {symbol for (symbol, _), state in states.items() if state == "normal"}
    amounts = sorted((x, s) for s, x, _, _ in rows if x is not None)
    risks = sorted((x, s) for s, _, x, _ in rows if x is not None)
    liquid = {s for _, s in amounts[len(amounts) // 4:]}
    stable = {s for _, s in risks[:3 * len(risks) // 4]}
    up = {s for s, _, _, ret in rows if ret is not None and ret > 0}
    guard = normal & liquid & stable
    return {
        "normal": normal,
        "guard": guard,
        "trend": guard & up,
        "price_trend": liquid & stable & up,
    }, evidence["observations_sha256"], (len(up), sum(r[3] is not None for r in rows))


def breadth_weight(positive, observed):
    if not 0 <= positive <= observed or not observed:
        raise ValueError("invalid breadth sample")
    return Decimal("0.5") if 2 * positive < observed else Decimal(1)


def append_targets(strategy, path, ranking, eligible=None):
    """Filter after scoring. Exits come from this account's own prior targets."""
    if eligible is not None:
        ranking = replace(ranking, ranked=tuple(s for s in ranking.ranked if s in eligible))
    if len(ranking.ranked) < strategy.top_n:
        raise ValueError(f"insufficient eligible names on {ranking.signal_date}")
    decision = strategy._decide_ranked(ranking, path.previous)
    path.signals.extend(decision.signals)
    path.previous = {s.symbol for s in decision.signals if s.target_weight > 0}
    return len(ranking.ranked)


def split_picks(ranked, filters, top_n):
    """Reserve half for the original ordering among normal stocks, no double sizing."""
    first = [s for s in ranked if s in filters["normal"]][:top_n // 2]
    remaining = filters["trend"].difference(first)
    second = [s for s in ranked if s in remaining][:top_n - len(first)]
    return set(first + second)


def exit_targets(path, day):
    # Actual holdings, including pending or blocked exits, stay with the engine.
    path.signals.extend(TargetWeightSignal(day, s, Decimal()) for s in sorted(path.previous))
    path.previous.clear()


def make_paths(con, days, config, candidates, evidence):
    strategy = MultiFactorStrategy(top_n=config["top_n"], allowed_security_types={"stock"})
    buffered = _RankBufferStrategy(top_n=config["top_n"], allowed_security_types={"stock"})
    paths = {name: SelectionPath() for name in (
        "plain", "normal", "guard", "trend", "price_trend", "balanced", "split"
    )}
    paths["keep40"] = SelectionPath(rank_buffer=True)
    windows, decisions, budgets = [], [], {}
    for i in range(TRAIN, len(days), TEST):
        train, test = days[i - TRAIN:i], days[i:i + TEST]
        dates = test[::config["rebalance_interval"]]
        observations = {
            s.factor_name: sum(d in evidence[s.factor_name] for d in train[:-1])
            for s in candidates
        }
        if not any(observations.values()):
            raise ValueError(f"no training IC evidence through {train[-1]}")
        info = dict(train=[train[0], train[-1]], test=[test[0], test[-1]],
                    observations=observations, decisions=[])
        decisions.append(info)
        try:
            selection = select_window(candidates, evidence, train)
        except InsufficientTrainingFactors as exc:
            for path in paths.values():
                exit_targets(path, test[0])
            info.update(gate="exit", reason=str(exc))
            specs = []
        else:
            specs = selection.selected_specs
            info.update(
                gate="pass", selection_sha256=replay.digest(selection.summary()),
                factors={s.factor_name: s.higher_is_better for s in specs},
            )
            for day in dates:
                ranking = rank_day(con, specs, day, strategy)
                filters, status_hash, breadth = screens(con, day)
                budgets[day] = breadth_weight(*breadth)
                sizes = {"plain": append_targets(strategy, paths["plain"], ranking)}
                sizes["keep40"] = append_targets(buffered, paths["keep40"], ranking)
                for name, eligible in filters.items():
                    sizes[name] = append_targets(strategy, paths[name], ranking, eligible)
                picks = split_picks(ranking.ranked, filters, strategy.top_n)
                sizes["split"] = append_targets(strategy, paths["split"], ranking, picks)
                # Fixed-factor comparator only in windows that passed the same gate.
                sizes["balanced"] = append_targets(
                    strategy, paths["balanced"], rank_day(con, BALANCED, day, strategy),
                    filters["normal"],
                )
                info["decisions"].append(dict(
                    day=day, pools=sizes, status_sha256=status_hash, breadth=breadth,
                    breadth_weight=budgets[day],
                ))
        windows.append(StockWindow(config, test, dates, specs, []))
    validate_windows(windows, days[TRAIN:])
    # Identical names and exit orders to plain. Only positive weights change.
    paths["breadth"] = SelectionPath(signals=[
        replace(s, target_weight=s.target_weight * budgets[s.signal_date])
        if s.target_weight else s for s in paths["plain"].signals
    ])
    return windows, decisions, paths


def evaluate(con, windows, path, baseline_picks):
    config = windows[0].config
    days = [d for window in windows for d in window.days]
    signals = path.signals
    changed = len(replay.selected(signals) - baseline_picks)
    signals_hash = replay.digest(signals)
    inputs = replay.market_inputs(
        con, signals, days, exclude_suspended=True, defer_action_checks=True,
        audit_slippage_bps=Decimal(config["slippage_bps"]),
    )
    stored = inputs.audit
    if stored is None:
        raise ValueError("status audit required")
    inferred = stored.with_adjacent_closes(inputs.quotes, inputs.events, days)
    reports = {}
    base = None
    for name, policy in (
        ("base", None), ("stored", stored), ("adjacent", inferred), ("stress", inferred)
    ):
        terms = config
        tax = Decimal()
        if name == "stress":
            terms = {**config, "slippage_bps": "10"}
            policy = copy(inferred)
            policy.slippage = Decimal(terms["slippage_bps"]) / 10000
            tax = Decimal("0.20")
        try:
            result = replay.replay(
                con, terms, signals, inputs, tax, use_plan_quantities=True,
                tradability_policy=policy,
            )
        except UnsettledStockAction as exc:
            # Discard this whole curve. Other execution policies have different
            # fills, so settlement must be checked separately for each one.
            reports[name] = dict(blocked=str(exc), signals_sha256=signals_hash)
            continue
        if policy is None:
            base = result
        audit = policy.report(inputs.quotes, base, result) if policy else None
        report = replay._continuous_report(
            result, windows, inputs,
            terms=dict(group=name, sizing="plan_quantity", dividend_tax=tax,
                       changed=changed, signals_sha256=signals_hash),
            missing_limits=0 if policy else replay._check_baseline_limits(base, inputs.quotes),
        )
        report.update(
            status_audit=audit, slippage_bps=terms["slippage_bps"],
            suspended_days_sha256=replay.digest(sorted(inputs.suspended_days)),
            suspended_days=len(inputs.suspended_days),
            unsupported_actions=sorted(
                (s, day) for day, actions in inputs.events.items()
                for s, event in actions.items() if event.kind == "unsupported"
            ),
            no_fills=not result.trades,
            invested_days=sum(p.market_value > 0 for p in result.equity_curve),
            average_exposure=sum(p.market_value / p.total_equity for p in result.equity_curve)
            / len(days),
            terminal_equity=result.final_equity, trades_sha256=replay.digest(result.trades),
            execution_events_sha256=replay.digest(result.execution_events),
        )
        reports[name] = report
    return reports


def paired_results(accounts):
    """Only compare fully replayed, invested paths on the same test dates."""
    reference = accounts["plain"]["adjacent"]
    rows = {}
    for name, scenarios in accounts.items():
        current = scenarios["adjacent"]
        if "blocked" in current or current["no_fills"]:
            rows[name] = {"blocked": current.get("blocked", "no fills")}
            continue
        row = {k: current[k] for k in (
            "total", "drawdown", "sharpe", "trades", "average_exposure", "two_sided_turnover",
        )}
        rows[name] = row
        stress = scenarios["stress"]
        row["stress_total"] = stress["total"] if stress.get("no_fills") is False else None
        if reference.get("no_fills") is not False:
            row["comparison_blocked"] = "unavailable baseline"
            continue
        pairs = list(zip(current["periods"], reference["periods"], strict=True))
        if any((a["start"], a["end"]) != (b["start"], b["end"]) for a, b in pairs):
            raise ValueError("unpaired return windows")
        row.update(
            total_delta=current["total"] - reference["total"],
            drawdown_delta=current["drawdown"] - reference["drawdown"],
            better_windows=sum(a["net_return"] > b["net_return"] for a, b in pairs),
            worse_windows=sum(a["net_return"] < b["net_return"] for a, b in pairs),
            windows=len(pairs),
        )
    return rows


def compare(con, store, period):
    replay.prepare_market(con, store, RELEASE, period.history, period.end)
    control = replay.control_digest(con, period.history, period.end)
    reference = replay.reference_days(con)
    config, candidates, _ = replay.baseline(con, 94, reference[-180:-60], reference[-60:])
    days = period_days(con, period)
    ambiguous = con.execute("""
        SELECT symbol, ex_date, count(*) FROM actions
        GROUP BY symbol, ex_date HAVING count(*) > 1 ORDER BY ALL
    """).fetchall()
    build_history(con, break_ambiguous_actions=True)
    # The final training close is the last possible label, even for a short final test.
    last_refit = TRAIN + (period.sessions - 1) // TEST * TEST
    evidence = daily_ics(con, days[0], days[last_refit - 1])
    windows, decisions, paths = make_paths(con, days, config, candidates, evidence)
    if not paths["plain"].signals:
        raise ValueError("no accepted windows for stock risk comparison")
    baseline_picks = replay.selected(paths["plain"].signals)
    reports = {name: evaluate(con, windows, path, baseline_picks) for name, path in paths.items()}
    if replay.control_digest(con, period.history, period.end) != control:
        raise ValueError("control inputs changed during replay")
    return dict(
        config={k: config[k] for k in (
            "top_n", "rebalance_interval", "initial_cash", "signal_lag", "lot_size",
            "portfolio_constraints", "selection_policy", "fee_model_version", *FEE_RATES,
        )},
        control_sha256=control, sessions_sha256=replay.digest(days),
        evidence_sha256=replay.digest({k: list(v.items()) for k, v in evidence.items()}),
        comparison_complete=all(r["adjacent"].get("no_fills") is False for r in reports.values()),
        comparison=paired_results(reports),
        ambiguous_actions=ambiguous, windows=decisions, accounts=reports,
    )


def run(periods):
    store = replay.WarmLayerStore()
    files = replay.verified_files(store, RELEASE)
    results = {}
    for label in periods:
        with duckdb.connect(config={
            "threads": 4, "memory_limit": "5GB", "max_temp_directory_size": "0B",
        }) as con:
            results[label] = compare(con, store, PERIODS[label])
    if replay.verified_files(store, RELEASE) != files:
        raise ValueError("warm inputs changed during replay")
    return dict(
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, unmodeled_equity_conversion=True,
        release=RELEASE, market_sha256=replay.digest(files), policy=POLICY,
        status_policy=STATUS_POLICY, factor_version=VERSION, seed_contract_run=94,
        periods=results,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--period", choices=PERIODS)
    parser.add_argument("--summary", action="store_true", help="Only show paired period results")
    args = parser.parse_args()
    output = run([args.period] if args.period else PERIODS)
    if args.summary:
        for result in output["periods"].values():
            del result["accounts"], result["windows"]
    print(json.dumps(output, default=str))
