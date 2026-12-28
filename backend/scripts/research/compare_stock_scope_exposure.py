"""Compare SH/SZ selection, a signal-day budget control, and matched exposure effects."""

import argparse
import json
from collections import Counter
from dataclasses import replace
from decimal import Decimal
from itertools import groupby

import duckdb

from app.backtest import TargetWeightSignal
from scripts.research import (
    compare_stock_candidate_risk as risk,
    compare_stock_factor_portfolios as portfolios,
    compare_stock_risk_filters as ref,
    replay_dynamic_stock_pool as replay,
)
from scripts.research.diagnose_stock_factors import PERIODS
from scripts.research.dynamic_stock_universe import VERSION, SelectionPath
from scripts.research.stock_exposure_attribution import linked_effects
from scripts.research.stock_status_audit import STATUS_POLICY
from scripts.research.stock_training_labels import LONG_TRAIN


def budget_path(original, scoped, top_n):
    """Only the signal-date roster determines the share of the SH/SZ request retained."""
    positives = Counter()
    eligible = Counter()
    seen = set()
    for s in original.signals:
        if s.target_weight > 0:
            key = s.signal_date, s.symbol
            if key in seen or s.target_weight * top_n != 1:
                raise ValueError("expected a unique equal-weight original roster")
            seen.add(key)
            positives[s.signal_date] += 1
            if s.symbol.endswith(risk.SCOPE["sh_sz"]):
                eligible[s.signal_date] += 1
    path = SelectionPath()
    budgets = []
    for day, group in groupby(scoped.signals, key=lambda s: s.signal_date):
        names = [s for s in group if s.target_weight > 0]
        if not names:
            ref.exit_targets(path, day)
            continue
        if (
            positives.pop(day, 0) != top_n
            or len(names) != top_n
            or len({s.symbol for s in names}) != top_n
            or any(
                not s.symbol.endswith(risk.SCOPE["sh_sz"]) or s.target_weight * top_n != 1
                for s in names
            )
        ):
            raise ValueError("expected paired equal-weight rosters")
        ratio = Decimal(eligible[day]) / top_n
        budgets.append(dict(day=day, eligible=eligible[day], budget=ratio))
        selected = {s.symbol for s in names} if ratio else set()
        path.signals.extend(
            TargetWeightSignal(day, s, Decimal()) for s in sorted(path.previous - selected)
        )
        if ratio:
            path.signals.extend(replace(s, target_weight=s.target_weight * ratio) for s in names)
        path.previous = selected
    if positives:
        raise ValueError("missing SH/SZ rebalance")
    return path, budgets


def summary(row):
    if "blocked" in row:
        return dict(blocked=row["blocked"])
    legs = row["attribution"]["legs"]
    info = {
        k: row[k]
        for k in (
            "total",
            "drawdown",
            "average_exposure",
            "two_sided_turnover",
            "trades",
            "equity_sha256",
            "trades_sha256",
            "execution_events_sha256",
            "suspended_days_sha256",
            "fees",
            "dividend_tax",
        )
    }
    return dict(
        **info,
        status_sha256=row["status_audit"]["inputs_sha256"],
        ledger_sha256=row["attribution"]["ledger_sha256"],
        suspended_with_quote=row["attribution"]["suspended_with_quote"],
        legs_sha256=replay.digest(legs),
        overnight_exposure=sum(d.prior_value / d.before for d in legs) / len(legs),
        intraday_exposure=sum(d.invested_open / d.before for d in legs) / len(legs),
        blocked_attempts=row["status_audit"]["blocked_attempts"],
    )


def pair(base, trial, cost, test):
    delta = portfolios.paired(base, trial, cost)
    if "blocked" in delta:
        return delta
    a, b = base["reports"][cost], trial["reports"][cost]
    if a["fees"] != b["fees"] or a["dividend_tax"] != b["dividend_tax"]:
        raise ValueError("mismatched costs")
    x, y = a["attribution"]["legs"], b["attribution"]["legs"]
    if [s.day for s in x] != test or x[0].before != y[0].before:
        raise ValueError("mismatched exposure inputs")
    effects = linked_effects(x, y)
    if abs(effects["net_delta"] - delta["total_delta"]) > Decimal("1e-23"):
        raise ValueError("exposure and portfolio return deltas differ")
    windows = []
    index = 0
    for left, right in zip(a["periods"], b["periods"], strict=True):
        stop = test.index(left["end"]) + 1
        detail = linked_effects(x[index:stop], y[index:stop])
        if test[index] != left["start"] or abs(
            detail["net_delta"] - (right["net_return"] - left["net_return"])
        ) > Decimal("1e-23"):
            raise ValueError("window attribution mismatch")
        windows.append({k: v for k, v in detail.items() if k != "components"})
        index = stop
    if index != len(test):
        raise ValueError("missing test window")
    peak = None
    if interval := a["attribution"]["own"]:
        i, j = test.index(interval["start"]) + 1, test.index(interval["end"]) + 1
        peak = dict(
            start=interval["start"],
            end=interval["end"],
            base_return=interval["net_return"],
            effects=linked_effects(x[i:j], y[i:j]),
        )
    return dict(**delta, effects=effects, windows=windows, base_drawdown_interval=peak)


def compare(con, store, period):
    history, control, days, config, candidates, evidence = risk.prepare_period(con, store, period)
    paths, scope = risk.scope_paths(con, days, config, candidates, evidence)
    scoped, windows, decisions = paths["sh_sz"]
    scaled, budgets = budget_path(paths["candidate"][0], scoped, risk.CANDIDATE.top_n)
    paths["budget"] = scaled, windows, decisions
    test = days[LONG_TRAIN:]
    accounts = {}
    for name, (path, windows, decisions) in paths.items():
        if name == "budget" and budgets and not path.signals:
            reports = {k: {"blocked": "zero SH/SZ budget on all signals"} for k in portfolios.COSTS}
        else:
            reports = portfolios.evaluate(
                con, path, windows, attribution_windows={}, include_legs=True
            )
        accounts[name] = dict(
            signals_sha256=replay.digest(path.signals), reports=reports, windows=decisions
        )
    comparisons = {
        f"{trial}_vs_{base}": {
            cost: pair(accounts[base], accounts[trial], cost, test) for cost in portfolios.COSTS
        }
        for base, trial in (("candidate", "sh_sz"), ("candidate", "budget"), ("budget", "sh_sz"))
    }
    for account in accounts.values():
        account["reports"] = {k: summary(row) for k, row in account["reports"].items()}
        account["windows_sha256"] = replay.digest(account.pop("windows"))
    if replay.control_digest(con, history, period.end) != control:
        raise ValueError("control inputs changed during exposure comparison")
    return dict(
        control_sha256=control,
        test_sha256=replay.digest(test),
        test=[test[0], test[-1]],
        sessions=len(test),
        scope=scope,
        fee_model=config["fee_model_version"],
        lot_size=config["lot_size"],
        constraints=config["portfolio_constraints"],
        budgets=budgets,
        accounts=accounts,
        comparisons=comparisons,
    )


def run(periods=PERIODS):
    store = replay.WarmLayerStore()
    files = replay.verified_files(store, ref.RELEASE)
    results = {}
    for label in periods:
        with duckdb.connect(
            config={"threads": 4, "memory_limit": "5GB", "max_temp_directory_size": "0B"}
        ) as con:
            results[label] = compare(con, store, ref.PERIODS[label])
    if replay.verified_files(store, ref.RELEASE) != files:
        raise ValueError("warm inputs changed during exposure comparison")
    return dict(
        research_only=True,
        pit_verified=False,
        tradability_verified=False,
        survivorship_bias_resolved=False,
        release=ref.RELEASE,
        seed_contract_run=94,
        market_sha256=replay.digest(files),
        initial_cash=replay.CAPITAL,
        status_policy=STATUS_POLICY,
        band_rule_version=ref.BAND_RULE_VERSION,
        factor_version=VERSION,
        ranking=risk.CANDIDATE.contract(LONG_TRAIN),
        budget_rule="signal_day_sh_sz_fraction_v1",
        periods=results,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--period", choices=PERIODS)
    args = parser.parse_args()
    print(json.dumps(run([args.period] if args.period else PERIODS), default=str, indent=2))
