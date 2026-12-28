"""Attribute the SH/SZ substitutions and compare one fixed trailing-leg rule and its reverse."""

import argparse
import json
from collections import defaultdict
from decimal import Decimal, localcontext

import duckdb

from app.backtest import TargetWeightSignal
from app.strategies import MultiFactorStrategy
from scripts.research import (
    compare_stock_candidate_risk as risk,
    compare_stock_factor_portfolios as portfolios,
    compare_stock_risk_filters as ref,
    compare_stock_scope_exposure as exposure,
    replay_dynamic_stock_pool as replay,
    stock_mix_attribution as mix,
)
from scripts.research.diagnose_stock_factors import PERIODS
from scripts.research.dynamic_stock_universe import VERSION, SelectionPath, rank_day
from scripts.research.stock_status_audit import STATUS_POLICY
from scripts.research.stock_training_labels import LONG_TRAIN

LOOKBACK = 20
VENUES = risk.SCOPE["sh_sz"]
EDGES = (("candidate", "sh_sz"), ("sh_sz", "strong"), ("sh_sz", "reverse"), ("reverse", "strong"))


def trailing_legs(con, names, grid):
    """Compound twenty observed close-to-open and open-to-close returns ending at t."""
    if len(grid) != LOOKBACK + 1 or sorted(set(grid)) != grid:
        raise ValueError("expected the complete trailing session grid")
    observations = defaultdict(list)
    rows = con.execute(
        """
        SELECT b.symbol,b.trade_date,b.segment,b.seq,b.adjusted_open,p.close
        FROM label_bars b JOIN panel p USING(symbol,trade_date,seq)
        WHERE b.symbol IN (SELECT unnest(?)) AND b.trade_date BETWEEN ? AND ?
        ORDER BY b.symbol,b.trade_date
    """,
        [list(names), grid[0], grid[-1]],
    ).fetchall()
    for symbol, day, segment, seq, opening, close in rows:
        observations[symbol].append((day, segment, seq, opening, close))
    scores = {}
    with localcontext() as ctx:
        ctx.prec = 48
        for s in names:
            history = observations[s]
            if len({r[0] for r in history}) != len(history):
                raise ValueError("duplicate replacement observation")
            if (
                [r[0] for r in history] != grid
                or len({r[1] for r in history}) != 1
                or any(
                    r[1] is None
                    or r[2] != history[0][2] + i
                    or not r[3]
                    or r[3] <= 0
                    or not r[4]
                    or r[4] <= 0
                    for i, r in enumerate(history)
                )
            ):
                continue
            overnight = intraday = Decimal(1)
            for prev, now in zip(history, history[1:], strict=False):
                overnight *= now[3] / prev[4]
                intraday *= now[4] / now[3]
            if abs(overnight * intraday - history[-1][4] / history[0][4]) > Decimal("1e-36"):
                raise ValueError("trailing returns do not reconcile")
            scores[s] = dict(
                overnight=overnight - 1, intraday=intraday - 1, score=min(overnight, intraday) - 1
            )
    return scores


def choose(reserve, k, scores):
    if k <= 0 or not k <= len(reserve) <= 2 * k or len(set(reserve)) != len(reserve):
        raise ValueError("invalid reserve")
    fallback = None
    if len(reserve) < 2 * k:
        fallback = "insufficient_reserve"
    elif set(scores) != set(reserve):
        fallback = "missing_history"
    if fallback:
        return reserve[:k], reserve[:k], fallback

    # Stable sorts retain the original full-market ranking on ties in either direction.
    def score(symbol):
        return scores[symbol]["score"]

    return (sorted(reserve, key=score, reverse=True)[:k], sorted(reserve, key=score)[:k], None)


def emit(path, day, selected, n):
    if len(selected) != n:
        raise ValueError("incomplete replacement roster")
    path.signals.extend(
        TargetWeightSignal(day, s, Decimal()) for s in sorted(path.previous - selected)
    )
    path.signals.extend(TargetWeightSignal(day, s, Decimal(1) / n) for s in sorted(selected))
    path.previous = selected


def replacement_paths(con, days, paths):
    original, _, _ = paths["candidate"]
    scoped, windows, decisions = paths["sh_sz"]
    before, after = mix.rosters(original.signals), mix.rosters(scoped.signals)
    n = risk.CANDIDATE.top_n
    if before.keys() != after.keys() or any(
        s.target_weight * n != 1
        for p in (original, scoped)
        for s in p.signals
        if s.target_weight > 0
    ):
        raise ValueError("inconsistent original targets")
    specs = {day: w.specs for w in windows for day in w.dates if w.specs}
    if set(specs) != {d for d, names in before.items() if names}:
        raise ValueError("inconsistent accepted dates")
    strategy = MultiFactorStrategy(top_n=n, allowed_security_types={"stock"})
    strong, reverse = SelectionPath(), SelectionPath()
    evidence = []
    for day in sorted(before):
        if not before[day]:
            for path in (strong, reverse):
                ref.exit_targets(path, day)
            continue
        core = before[day] & after[day]
        k = n - len(core)
        high = low = []
        if k:
            ranked = rank_day(con, specs[day], day, strategy).ranked
            if set(ranked[:n]) != before[day]:
                raise ValueError("ranking differs from the original targets")
            reserve = [s for s in ranked[n:] if s.endswith(VENUES)][: 2 * k]
            if set(reserve[:k]) | core != after[day]:
                raise ValueError("reserve differs from the SH/SZ comparison")
            idx = days.index(day)
            scores = trailing_legs(con, reserve, days[idx - LOOKBACK : idx + 1])
            high, low, fallback = choose(reserve, k, scores)
            evidence.append(
                dict(
                    day=day,
                    k=k,
                    reserve=reserve,
                    scores=scores,
                    ties=len(scores) - len({v["score"] for v in scores.values()}),
                    fallback=fallback,
                    strong=high,
                    reverse=low,
                    strong_changes=len(set(high) - after[day]),
                    reverse_changes=len(set(low) - after[day]),
                )
            )
        emit(strong, day, core | set(high), n)
        emit(reverse, day, core | set(low), n)
    return dict(
        strong=(strong, windows, decisions), reverse=(reverse, windows, decisions)
    ), evidence


def compare_pair(accounts, paths, base, trial, cost, test, details):
    result = exposure.pair(accounts[base], accounts[trial], cost, test)
    if "blocked" in result:
        return result
    if cost == "adjacent" or details:
        result["holdings"] = mix.explain(
            accounts[base]["reports"][cost]["attribution"],
            accounts[trial]["reports"][cost]["attribution"],
            paths[base][0].signals,
            paths[trial][0].signals,
            result["effects"],
            details=details,
        )
    return result


def compare(con, store, period, *, details=False):
    history, control, days, config, candidates, evidence = risk.prepare_period(con, store, period)
    paths, scope = risk.scope_paths(con, days, config, candidates, evidence)
    trials, observations = replacement_paths(con, days, paths)
    if (
        len(observations) != scope["affected_dates"]
        or sum(o["k"] for o in observations) != scope["replaced_targets"]
    ):
        raise ValueError("unreconciled replacements")
    paths.update(trials)
    test = days[LONG_TRAIN:]
    accounts = {}
    for name, (path, windows, decisions) in paths.items():
        reports = portfolios.evaluate(
            con, path, windows, attribution_windows={}, include_symbols=True
        )
        accounts[name] = dict(
            signals_sha256=replay.digest(path.signals), reports=reports, windows=decisions
        )
    comparisons = {
        f"{trial}_vs_{base}": {
            cost: compare_pair(accounts, paths, base, trial, cost, test, details)
            for cost in portfolios.COSTS
        }
        for base, trial in EDGES
    }
    for account in accounts.values():
        account["reports"] = {k: exposure.summary(v) for k, v in account["reports"].items()}
        account["windows_sha256"] = replay.digest(account.pop("windows"))
    if replay.control_digest(con, history, period.end) != control:
        raise ValueError("control inputs changed during replacement comparison")
    return dict(
        control_sha256=control,
        test_sha256=replay.digest(test),
        test=[test[0], test[-1]],
        scope=scope,
        ranking_sha256=replay.digest(observations),
        rebalances=observations,
        constraints=config["portfolio_constraints"],
        fee_model=config["fee_model_version"],
        lot_size=config["lot_size"],
        accounts=accounts,
        comparisons=comparisons,
    )


def compact(row):
    for pair in row["comparisons"].values():
        for r in pair.values():
            if "blocked" in r:
                continue
            r.pop("base_drawdown_interval")
            r.pop("windows")
            if data := r.get("holdings"):
                data.pop("by_signal")
                data["extremes"] = {
                    field: {s: rows[:1] for s, rows in groups.items()}
                    for field, groups in data["extremes"].items()
                }
    for obs in row["rebalances"]:
        obs.pop("scores")
    return row


def run(periods=PERIODS, *, summary=False, details=False):
    if summary and details:
        raise ValueError("select one output mode")
    store = replay.WarmLayerStore()
    files = replay.verified_files(store, ref.RELEASE)
    results = {}
    for label in periods:
        with duckdb.connect(
            config={"threads": 4, "memory_limit": "5GB", "max_temp_directory_size": "0B"}
        ) as con:
            row = compare(con, store, ref.PERIODS[label], details=details)
            results[label] = compact(row) if summary else row
    if replay.verified_files(store, ref.RELEASE) != files:
        raise ValueError("warm inputs changed during replacement comparison")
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
        lookback=LOOKBACK,
        rule="sh_sz_min_leg_2k_v1",
        periods=results,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--period", choices=PERIODS)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--summary", action="store_true")
    mode.add_argument("--details", action="store_true")
    args = parser.parse_args()
    print(
        json.dumps(
            run(
                [args.period] if args.period else PERIODS,
                summary=args.summary,
                details=args.details,
            ),
            default=str,
            indent=2,
        )
    )
