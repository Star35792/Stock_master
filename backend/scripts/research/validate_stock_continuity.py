"""One stock ledger across all four historical samples. Run from backend/.

The anchored schedule keeps every original signal and refit date. The regular
schedule removes the 50-day bridge reset, moving the last sample by ten days.
"""

import argparse
import json
from collections import defaultdict
from dataclasses import asdict, replace
from decimal import Decimal

import duckdb

from app.backtest import TargetWeightSignal
from app.strategies import FactorScoreSpec, MultiFactorStrategy
from scripts.research import (
    compare_stock_candidate_risk as risk,
    compare_stock_dual_rankings as dual,
    compare_stock_factor_portfolios as portfolios,
    compare_stock_fallbacks as fallback,
    compare_stock_gate_effects as gates,
    compare_stock_risk_filters as ref,
    replay_dynamic_stock_pool as replay,
)
from scripts.research.continuous_stock_replay import FEE_RATES, validate_windows
from scripts.research.diagnose_stock_factors import PERIODS
from scripts.research.dynamic_stock_universe import VERSION, SelectionPath, daily_ics, rank_day
from scripts.research.stock_market_alignment import load_markets
from scripts.research.stock_training_labels import HOLD, LONG_TRAIN

SENSITIVITY = {"style_low": dual.SPREAD / 2, "style_high": dual.SPREAD * Decimal("1.5")}
REGULAR = ("baseline", "split", "style")
ACCOUNTS = ("baseline", "long", "split", "style", "style75", *SENSITIVITY,
            *(f"regular_{name}" for name in REGULAR))
BATCH = 64


def account_contract(name):
    if name not in ACCOUNTS:
        raise ValueError("unknown account")
    key = name.removeprefix("regular_")
    baseline = key == "baseline"
    first = 0 if baseline else dual.SIZE if key == "long" else dual.SIZE // 2
    threshold = {"style": dual.SPREAD, "style75": dual.SPREAD, **SENSITIVITY}.get(key)
    return dict(
        calendar="regular" if name.startswith("regular_") else "anchored",
        target_suffixes=None if baseline else dual.VENUES,
        long_seats=first, v2_seats=dual.SIZE - first,
        primary_priority="long" if first else "v2",
        target_budget=Decimal("0.75") if key == "style75" else Decimal(1),
        rejection_ranking="balanced",
        rejection_multiplier=Decimal("0.3") if baseline else Decimal(1),
        style_spread_above=threshold,
    )


def positive_baskets(path):
    """Discard local exits only. Global exits are rebuilt from actual target transitions."""
    baskets = defaultdict(dict)
    seen = set()
    for s in path.signals:
        key = s.signal_date, s.symbol
        if s.target_weight < 0 or key in seen:
            raise ValueError("negative or duplicate target")
        seen.add(key)
        if s.target_weight > 0:
            baskets[s.signal_date][s.symbol] = s.target_weight
    return dict(baskets)


def continuous_path(baskets, windows):
    dates = [d for w in windows for d in w.dates]
    if dates != sorted(set(dates)) or set(dates) != set(baskets):
        raise ValueError("incomplete continuous target calendar")
    path = SelectionPath()
    for day in dates:
        current = baskets[day]
        if len(current) != dual.SIZE or any(x <= 0 for x in current.values()):
            raise ValueError("incomplete continuous target basket")
        total = sum(current.values())
        if len(set(current.values())) != 1 or total not in (
            Decimal(1), Decimal("0.30"), Decimal("0.75"),
        ):
            raise ValueError("unexpected continuous target budget")
        for symbol in sorted(path.previous - current.keys()):
            path.signals.append(TargetWeightSignal(day, symbol, Decimal(0)))
        for symbol, weight in sorted(current.items()):
            path.signals.append(TargetWeightSignal(day, symbol, weight))
        path.previous = set(current)
    return path


def segment_targets(con, paths, decisions, *, sensitivity):
    """Recreate the original all-venue v2 30% reference before merging calendars."""
    top = MultiFactorStrategy(top_n=dual.SIZE, allowed_security_types={"stock"})
    base = SelectionPath()
    targets = {n: positive_baskets(paths[n][0]) for n in ("long", "split", "style")}
    for w in decisions:
        fit = w["secondary"]
        passed = fit["gate"] == "pass"
        specs = [FactorScoreSpec(**s) for s in fit["selected"]] if passed else ref.BALANCED
        scale = Decimal(1) if passed else Decimal("0.3")
        for row in w["decisions"]:
            d = row["day"]
            ranked = rank_day(con, specs, d, top)
            ref.append_targets(top, base, ranked, scale=scale)
            if not sensitivity:
                continue
            # When both rules agree, reuse the same signal. Otherwise use
            # the already-defined fixed ranking, with the same SH/SZ scope.
            spread = row["style"]["spread"]
            fixed = None
            for name, threshold in SENSITIVITY.items():
                selected = targets["split"][d]
                if spread > threshold:
                    if row["style"]["switch"]:
                        selected = targets["style"][d]
                    else:
                        if fixed is None:
                            ranking = rank_day(con, ref.BALANCED, d, top)
                            picks = [s for s in ranking.ranked if s.endswith(dual.VENUES)]
                            fixed = {s: Decimal(1) / dual.SIZE for s in picks[:dual.SIZE]}
                        selected = fixed
                targets.setdefault(name, {})[d] = selected
    targets["baseline"] = positive_baskets(base)
    if sensitivity:
        scaled = risk.scaled_path(paths["style"][0], {}, fixed=Decimal("0.75"))
        targets["style75"] = positive_baskets(scaled)
    return targets


def join_windows(previous, current, first_days):
    """Extend the final 50-session valuation block without inventing a rebalance."""
    if not previous or not first_days or len(previous[-1].days) + len(first_days) != ref.TEST:
        raise ValueError("unexpected short block at calendar join")
    tail = previous[-1]
    days = tail.days + first_days
    if tail.dates != days[::HOLD] or days != sorted(set(days)):
        raise ValueError("join would lose a scheduled rebalance")
    return [*previous[:-1], replace(tail, days=days), *current]


def preserve_panel(con, index, period):
    """Keep the full stock coverage and participation keys, not a selected-name panel."""
    table = f"sample_{index}"
    count = con.execute(
        "SELECT count(*) FROM panel WHERE trade_date BETWEEN ? AND ?", [period.start, period.end],
    ).fetchone()[0]
    con.execute(f"""
        CREATE TEMP TABLE {table} AS
        SELECT b.symbol, p.trade_date, p.ret_1d, b.amount
        FROM panel p LEFT JOIN label_bars b USING(symbol,trade_date)
        WHERE p.trade_date BETWEEN ? AND ?
    """, [period.start, period.end])
    # A duplicate label must not cancel out an unrelated missing label.
    if con.execute(f"SELECT count(*), count(symbol) FROM {table}").fetchone() != (count, count):
        raise ValueError("incomplete full-market sample")
    con.execute("""
        DROP TABLE temp.panel;
        DROP TABLE temp.label_bars;
        DROP TABLE temp.adjustments;
        DROP VIEW temp.invalid_events;
    """)
    return table


def prepare_study(con, store, *, periods=PERIODS, inspect_regular=None):
    """Form the same independent fits, then expose the union of all test-day keys."""
    if periods not in (PERIODS, ("earliest", *PERIODS)):
        raise ValueError("unexpected continuity segments")
    slices, details = [], {}
    anchored, regular = [], []
    regular_models = (*REGULAR, "long") if periods[0] == "earliest" else REGULAR
    baskets = {name: {} for name in ACCOUNTS}
    for model in regular_models:
        baskets.setdefault(f"regular_{model}", {})
    first_history = first_config = None
    for i, label in enumerate(periods):
        period = ref.PERIODS[label]
        history, control, days, config, candidates, daily = risk.prepare_period(
            con, store, period, attached=bool(i),
        )
        if i == 0:
            first_history, first_config = history, config
        if config != first_config:
            raise ValueError("different execution configurations across periods")
        paths, fits, policy = dual.make_paths(con, days, config, candidates, daily)
        windows = paths["split"][1]
        validate_windows(windows, days[LONG_TRAIN:])
        local = segment_targets(con, paths, fits, sensitivity=True)
        details[label] = dict(
            control_sha256=control, sessions_sha256=replay.digest(days),
            decisions_sha256=replay.digest(fits),
            target_sha256={
                k: gates.target_digest(continuous_path(target, windows).signals)
                for k, target in local.items()
            },
            spreads=[(d["day"], d["style"]["spread"]) for f in fits for d in f["decisions"]],
        )
        for key, target in local.items():
            baskets[key].update(target)
        anchored.extend(windows)
        regular_days, regular_fits = days, fits
        # Only the 410-day sample ends mid-cycle before another period.
        if regular and len(regular[-1].days) < ref.TEST:
            shift = ref.TEST - len(regular[-1].days)
            offset_days = days[shift:]
            last = LONG_TRAIN + (len(offset_days) - LONG_TRAIN - 1) // ref.TEST * ref.TEST
            offset_daily = daily_ics(con, offset_days[0], offset_days[last-1])
            shifted, shifted_fits, _ = dual.make_paths(
                con, offset_days, config, candidates, offset_daily,
            )
            regular_days, regular_fits = offset_days, shifted_fits
            local = segment_targets(con, shifted, shifted_fits, sensitivity=False)
            regular = join_windows(
                regular, shifted["split"][1], days[LONG_TRAIN:LONG_TRAIN+shift],
            )
            details[label].update(
                regular_shift=shift, regular_fit_sha256=replay.digest(shifted_fits),
                regular_spreads=[
                    (d["day"], d["style"]["spread"]) for f in shifted_fits for d in f["decisions"]
                ],
            )
        else:
            regular.extend(windows)
        for name in regular_models:
            baskets[f"regular_{name}"].update(local[name])
        if inspect_regular is not None:
            details[label]["regular_check"] = inspect_regular(
                con, label, regular_days, regular_fits,
            )
        slices.append(preserve_panel(con, i, period))
        if control != replay.control_digest(con, history, period.end):
            raise ValueError("period control changed")

    end = anchored[-1].days[-1]
    replay.set_market_dates(con, first_history, end)
    sample = " UNION ALL ".join(f"FROM {table}" for table in slices)
    con.execute(f"CREATE TEMP VIEW panel AS {sample}")
    con.execute("CREATE TEMP VIEW label_bars AS SELECT symbol,trade_date,amount FROM panel")
    test = [
        r[0] for r in con.execute(
            "SELECT trade_date FROM sessions WHERE trade_date>=? ORDER BY 1",
            [anchored[0].days[0]],
        ).fetchall()
    ]
    for windows in (anchored, regular):
        validate_windows(windows, test)
    if [d for w in regular for d in w.dates] != test[::HOLD]:
        raise ValueError("regular calendar shifted")
    if [w.days[0] for w in regular] != test[::ref.TEST]:
        raise ValueError("regular refit shifted")
    prepared = {}
    for name, targets in baskets.items():
        windows = regular if name.startswith("regular_") else anchored
        prepared[name] = continuous_path(targets, windows), windows
    return prepared, test, details, first_history, first_config, policy


def run(accounts=ACCOUNTS, *, summary=False, on_progress=None):
    """Read-only. Account callbacks receive summaries only and cannot change targets."""
    if not accounts or len(set(accounts)) != len(accounts) or set(accounts) - set(ACCOUNTS):
        raise ValueError("invalid accounts")
    store = replay.WarmLayerStore()
    files = replay.verified_files(store, ref.RELEASE)
    with duckdb.connect(config={
        "threads": 4, "memory_limit": "5GB", "max_temp_directory_size": "0B",
    }) as con:
        prepared, days, details, history, config, policy = prepare_study(con, store)
        control = replay.control_digest(con, history, days[-1])
        markets = load_markets(con, days)
        reports = {}
        for name in accounts:
            path, windows = prepared[name]
            validate_windows(windows, days)
            account = portfolios.evaluate(
                con, path, windows, markets=markets, scenarios=gates.SCENARIOS,
                batch_size=BATCH, include_equity=not summary,
            )
            for report in account.values():
                report.update(
                    targets_sha256=gates.target_digest(path.signals),
                    concentration=fallback.concentration(report),
                )
            brief = {k: gates.compact(v) for k, v in account.items()}
            reports[name] = brief if summary else account
            if on_progress:
                on_progress(name, brief)
        if control != replay.control_digest(con, history, days[-1]) or markets != load_markets(
            con, days,
        ):
            raise ValueError("continuous replay inputs changed")
    if files != replay.verified_files(store, ref.RELEASE):
        raise ValueError("warm release changed")
    out = dict(
        policy="stock_continuity_v1", seed_contract_run=94, factor_version=VERSION,
        release=ref.RELEASE, market_sha256=replay.digest(files), control_sha256=control,
        primary=risk.CANDIDATE.contract(LONG_TRAIN), secondary=policy.to_snapshot(),
        fixed_specs=[asdict(s) for s in ref.BALANCED],
        contracts={k: account_contract(k) for k in accounts},
        style_thresholds={"style": dual.SPREAD, **SENSITIVITY},
        execution={k: config[k] for k in (
            "initial_cash", "top_n", "rebalance_interval", "signal_lag", "lot_size",
            "portfolio_constraints", "fee_model_version", *FEE_RATES,
        )},
        status_policy=ref.STATUS_POLICY, adjacent_policy=gates.ADJACENT_SCENARIO_VERSION,
        band_rule_version=ref.BAND_RULE_VERSION, symbol_batch=BATCH, segments=details,
        start=days[0], end=days[-1], sessions=len(days), calendar_sha256=replay.digest(days),
        markets={k: v.summary() for k, v in markets.items()},
        accounts=reports, research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, unmodeled_equity_conversion=True,
    )
    if not summary:
        out.update(dates=days, levels={k: v.levels for k, v in markets.items()})
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", action="append", choices=ACCOUNTS)
    parser.add_argument("--summary", action="store_true")
    args = parser.parse_args()
    print(json.dumps(run(args.account or ACCOUNTS, summary=args.summary),
                     sort_keys=True, default=str))
