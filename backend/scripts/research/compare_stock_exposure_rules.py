"""Paired stock exposure checks on a single 2,210-session fixed calendar.

Run from backend/. The early stress period was inspected before these rules were
proposed. No account is a holdout and no output changes a trading configuration.
"""

import argparse
import gc
import json
from collections import Counter
from dataclasses import asdict, replace
from decimal import Decimal
from math import prod

import duckdb

from scripts.research import (
    compare_stock_candidate_risk as risk,
    compare_stock_factor_portfolios as portfolios,
    compare_stock_fallbacks as fallback,
    compare_stock_gate_effects as gates,
    compare_stock_risk_filters as ref,
    replay_dynamic_stock_pool as replay,
    validate_stock_continuity as study,
    validate_stock_earliest as earliest,
)
from scripts.research.continuous_stock_replay import FEE_RATES, validate_windows
from scripts.research.dynamic_stock_universe import VERSION, SelectionPath
from scripts.research.stock_market_alignment import load_markets
from scripts.research.stock_training_labels import HOLD, LONG_TRAIN

PERIODS = ("earliest", *study.PERIODS)
LENGTHS = (600, 600, 360, 410, 240)
GROUPS = {
    "baseline": {"baseline": "reject30", "baseline_full": "full"},
    "style": {
        "style": "full", "style_reject30": "reject30", "style_joint30": "joint30",
        "style_breadth30": "breadth30", "style_breadth50": "breadth50",
        "style75": "fixed75",
    },
    "split": {"split": "full"},
    "long": {"long": "full"},
}
EDGES = (
    ("style", "style_reject30"), ("baseline_full", "baseline"),
    ("baseline", "style_reject30"), ("baseline_full", "style"),
    ("style", "style75"), ("style", "style_breadth50"),
    ("style", "style_breadth30"), ("style_breadth30", "style_joint30"),
    ("style_reject30", "style_joint30"), ("split", "style"),
)
ONE = Decimal(1)
LOW = Decimal("0.30")
HALF = Decimal("0.50")
N = 20


def observe(con, label, days, fits):
    """Collect breadth only on actual regular signal closes before dropping the panel."""
    dates = days[LONG_TRAIN::HOLD]
    if dates != [row["day"] for w in fits for row in w["decisions"]]:
        raise ValueError("signal calendar differs from training")
    counts = earliest.training_counts(days, fits)
    local = risk.signal_breadth(con, dates)
    observations = []
    for w in fits:
        for row in w["decisions"]:
            d = row["day"]
            observations.append(dict(
                day=d, refit=w["test"][0], cutoff=w["train"][1],
                primary=w["primary"]["gate"], secondary=w["secondary"]["gate"],
                switched=row["style"]["switch"], positive=local[d]["positive"],
                observed=local[d]["observed"],
            ))
    return dict(
        observations=observations, training_sha256=replay.digest(counts),
        warmup=earliest.warmup(con, days) if label == "earliest" else None,
    )


def classify(row):
    if (
        row["secondary"] not in {"pass", "exit"} or row["primary"] not in {"pass", "exit"}
        or not row["cutoff"] < row["refit"] <= row["day"]
    ):
        raise ValueError("invalid exposure decision")
    narrow = ref.breadth_weight(row["positive"], row["observed"]) == HALF
    return row["secondary"] == "exit", narrow


def rule_budgets(row):
    rejected, narrow = classify(row)
    return dict(
        full=ONE, reject30=LOW if rejected else ONE, joint30=LOW if rejected and narrow else ONE,
        breadth30=LOW if narrow else ONE, breadth50=HALF if narrow else ONE,
        fixed75=Decimal("0.75"),
    )


def regime(row):
    rejected, narrow = classify(row)
    return ("reject" if rejected else "pass") + ("_narrow" if narrow else "_wide")


def budget_paths(source, rows, group):
    """Only change equal positive weights. Validate the old v2 budget independently."""
    dates = [row["day"] for row in rows]
    baskets = study.positive_baskets(source)
    if not dates or dates != sorted(set(dates)) or dates != list(baskets):
        raise ValueError("missing or unordered signal dates")
    amounts = {row["day"]: rule_budgets(row) for row in rows}
    for d, basket in baskets.items():
        reference = amounts[d]["reject30" if group == "baseline" else "full"]
        if len(basket) != N or set(basket.values()) != {reference/N}:
            raise ValueError("unexpected reference budget")
    return {
        name: source if name == group else SelectionPath(signals=[
            replace(s, target_weight=amounts[s.signal_date][rule]/N)
            if s.target_weight else s for s in source.signals
        ])
        for name, rule in GROUPS[group].items()
    }


def budget_contracts(groups, rows):
    """Separate each list's selection policy from its final portfolio budget."""
    budgets = {regime(q): rule_budgets(q) for q in rows}
    return {
        name: dict(
            ranking=group, budget_rule=rule,
            targets={state: values[rule] for state, values in budgets.items()},
            budget_sha256=replay.digest([(q["day"], rule_budgets(q)[rule]) for q in rows]),
        )
        for group in groups for name, rule in GROUPS[group].items()
    }


def validate_grid(days, rows):
    if len(days) != sum(LENGTHS) or days != sorted(set(days)):
        raise ValueError("unexpected long calendar")
    if [row["day"] for row in rows] != days[::HOLD]:
        raise ValueError("shifted signal close")
    for row, i in zip(rows, range(0, len(days), HOLD), strict=True):
        classify(row)
        anchor = i // ref.TEST * ref.TEST
        if row["refit"] != days[anchor] or (anchor and row["cutoff"] != days[anchor-1]):
            raise ValueError("shifted or stale training decision")
    return {
        key: dict(
            signals=len(block), distinct_refits=len({q["refit"] for q in block}),
            switched=sum(q["switched"] for q in block),
            samples=[min(q["observed"] for q in block), max(q["observed"] for q in block)],
        )
        for key in sorted({regime(q) for q in rows})
        if (block := [q for q in rows if regime(q) == key])
    }

def segments(nav, lengths=LENGTHS):
    """Use the last close of the prior segment to include the first day's P&L."""
    if any(n < 1 for n in lengths) or sum(lengths) != len(nav):
        raise ValueError("segment length mismatch")
    offset, prior = 0, nav[0]
    result = []
    for length in lengths:
        end = offset + length
        peak, worst = prior, Decimal()
        for value in nav[offset:end]:
            peak = max(peak, value)
            worst = min(worst, value/peak-1)
        result.append(dict(total=nav[end-1]/prior-1, drawdown=worst))
        offset, prior = end, nav[end-1]
    return result


def cycle_returns(days, nav, rows):
    """s close to next signal close. The signal day's P&L belongs to the prior basket."""
    if (
        len(nav) != len(days) or len(nav) < 2 or days != sorted(set(days))
        or [row["day"] for row in rows] != days[::HOLD] or any(x <= 0 for x in nav)
    ):
        raise ValueError("cycle calendar or equity mismatch")
    cycles = [
        (regime(q), q["switched"], nav[min(i+HOLD, len(nav)-1)]/nav[i])
        for i, q in zip(range(0, len(nav), HOLD), rows, strict=True)
    ]
    totals = {
        key: prod(value for k, _, value in cycles if k == key)-1
        for key in sorted({k for k, _, _ in cycles})
    }
    if abs(prod(1+value for value in totals.values()) - nav[-1]/nav[0]) > Decimal("1e-20"):
        raise ValueError("signal returns do not reconcile")
    return dict(
        cells=totals,
        by_switch={
            str(flag): prod(value for _, switched, value in cycles if switched == flag)-1
            for flag in (False, True) if any(switched == flag for _, switched, _ in cycles)
        },
        cycles_sha256=replay.digest(cycles),
    )


def diagnostics(result, days, rows):
    if [p.trade_date for p in result.equity_curve] != days:
        raise ValueError("unexpected ledger calendar")
    nav = [p.total_equity for p in result.equity_curve]
    boundary = LENGTHS[0]
    trades = [t for t in result.trades if t.trade_date < days[boundary]]
    return dict(
        prefix=dict(
            equity_sha256=replay.digest(nav[:boundary]),
            trades_sha256=replay.digest(trades), trades=len(trades),
            execution_events_sha256=replay.digest([
                e for e in result.execution_events if e.trade_date < days[boundary]
            ]),
            flat_at_initial_cash=all(value == result.initial_cash for value in nav[:boundary]),
        ),
        segments=segments(nav) if result.trades else None,
        attribution=cycle_returns(days, nav, rows) if result.trades else None,
        ending_exposure=result.equity_curve[-1].market_value / nav[-1],
        small_star_buys=sum(
            t.side == "buy" and t.symbol.startswith("688") and t.quantity < 200
            for t in result.trades
        ),
    )


def target_proof(path, windows):
    """Reconstruct the two standalone controls without spurious opening liquidations."""
    baskets = study.positive_baskets(path)
    result = dict(combined=gates.target_digest(path.signals))
    for name, blocks in (("earliest", windows[:10]), ("later", windows[10:])):
        local = {d: baskets[d] for w in blocks for d in w.dates}
        reset = study.continuous_path(local, blocks)
        result[name] = gates.target_digest(reset.signals)
    return result


def group_replay(con, name, data, rows, days, markets, summary):
    source, windows = data
    validate_windows(windows, days)
    accounts = budget_paths(source, rows, name)
    paths = portfolios.evaluate_budgets(
        con, accounts, windows, scenarios=gates.SCENARIOS, batch_size=study.BATCH,
        markets=markets, include_equity=not summary,
        measure_execution=lambda result: diagnostics(result, days, rows),
    )
    for key, scenarios in paths.items():
        digest = gates.target_digest(accounts[key].signals)
        for a in scenarios.values():
            a["targets_sha256"] = digest
            a["concentration"] = fallback.concentration(a)
    return paths, target_proof(source, windows)


def run(groups=tuple(GROUPS), *, summary=False, on_progress=None):
    if not groups or len(set(groups)) != len(groups) or set(groups) - GROUPS.keys():
        raise ValueError("unexpected exposure groups")
    store = replay.WarmLayerStore()
    files = replay.verified_files(store, ref.RELEASE)
    with duckdb.connect(config={
        "threads": 4, "memory_limit": "5GB", "max_temp_directory_size": "0B",
    }) as con:
        prepared, days, info, history, config, policy = study.prepare_study(
            con, store, periods=PERIODS, inspect_regular=observe,
        )
        # Execution materializes Python objects per security-day. Lower DuckDB's
        # own memory ceiling and drop each price group before reading the next.
        con.execute("SET threads=2; SET memory_limit='1900MB'")
        rows = [q for k in PERIODS for q in info[k]["regular_check"]["observations"]]
        grid = validate_grid(days, rows)
        markets = load_markets(con, days)
        control = replay.control_digest(con, history, days[-1])
        accounts, proof = {}, {}
        for name in groups:
            if on_progress:
                on_progress(name, None)
            reports, proof[name] = group_replay(
                con, name, prepared["regular_"+name], rows, days, markets, summary,
            )
            accounts.update(reports)
            gc.collect()
            if on_progress:
                on_progress(name, {n: gates.compact(z["adjacent"]) for n, z in reports.items()})
        if control != replay.control_digest(con, history, days[-1]) or markets != load_markets(
            con, days,
        ):
            raise ValueError("exposure replay sources changed")
    if files != replay.verified_files(store, ref.RELEASE):
        raise ValueError("warm release changed")
    comparisons = {
        f"{after}_vs_{before}": {
            k: gates.compare_reports(accounts[before][k], accounts[after][k])
            for k in gates.SCENARIOS
        }
        for before, after in EDGES if before in accounts and after in accounts
    }
    result = dict(
        policy="stock_exposure_pairs_v1", seed_contract_run=94, factor_version=VERSION,
        release=ref.RELEASE, market_sha256=replay.digest(files), control_sha256=control,
        calendar_sha256=replay.digest(days), start=days[0], end=days[-1], sessions=len(days),
        status_policy=ref.STATUS_POLICY, adjacent_policy=gates.ADJACENT_SCENARIO_VERSION,
        band_rule_version=ref.BAND_RULE_VERSION, symbol_batch=study.BATCH,
        primary=risk.CANDIDATE.contract(LONG_TRAIN), secondary=policy.to_snapshot(),
        fixed_specs=[asdict(s) for s in ref.BALANCED],
        execution={k: config[k] for k in (
            "initial_cash", "top_n", "rebalance_interval", "signal_lag", "lot_size",
            "portfolio_constraints", "fee_model_version", *FEE_RATES,
        )},
        markets={k: v.summary() for k, v in markets.items()},
        budget_contracts=budget_contracts(groups, rows), targets=proof, cells=grid,
        source_contracts={
            k: {**study.account_contract(k), "calendar": "regular"} for k in groups
        },
        counts=dict(Counter(q["secondary"] for q in rows)),
        comparisons=comparisons, accounts=accounts, history_previously_inspected=True,
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, unmodeled_equity_conversion=True,
    )
    if summary:
        result["accounts"] = {
            k: {s: gates.compact(r) for s, r in v.items()} for k, v in accounts.items()
        }
    else:
        result.update(
            dates=days, segments=info, levels={k: v.levels for k, v in markets.items()},
        )
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summary", action="store_true")
    parser.add_argument("--group", action="append", choices=GROUPS)
    args = parser.parse_args()
    print(json.dumps(run(args.group or tuple(GROUPS), summary=args.summary),
                     sort_keys=True, default=str))
