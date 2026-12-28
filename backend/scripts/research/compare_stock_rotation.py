"""Matched same-budget timing trials. Run from backend/, only historical research."""

import argparse
import gc
import json
from dataclasses import asdict, replace
from datetime import timedelta
from decimal import Decimal
from itertools import groupby

import duckdb

from app.strategies import MultiFactorStrategy
from scripts.research import (
    compare_stock_candidate_risk as risk,
    compare_stock_dual_rankings as dual,
    compare_stock_exposure_rules as exposure,
    compare_stock_factor_portfolios as portfolios,
    compare_stock_gate_effects as gates,
    compare_stock_risk_filters as ref,
    replay_dynamic_stock_pool as replay,
    stock_rotation as rotation,
    stock_rotation_attribution as effects,
    validate_stock_continuity as study,
    validate_stock_earliest as earliest,
    validate_stock_schedule as schedule,
)
from scripts.research.continuous_stock_replay import FEE_RATES
from scripts.research.dynamic_stock_universe import VERSION
from scripts.research.stock_market_alignment import load_markets
from scripts.research.stock_training_labels import HOLD, LONG_TRAIN

SAMPLES = ("recent", "full")


def aligned_periods(dates):
    """Finish the 410-day bridge with ten more days. No refit at the old boundary."""
    if len(dates) != sum(exposure.LENGTHS) or dates != sorted(set(dates)):
        raise ValueError("unexpected rotation history")
    offset = 0
    periods = {}
    for key, count in zip(exposure.PERIODS, exposure.LENGTHS, strict=True):
        period = ref.PERIODS[key]
        if dates[offset] != period.start or dates[offset+count-1] != period.end:
            raise ValueError("unexpected historical boundary")
        offset += count
        periods[key] = period
    boundary = len(dates)-periods["recent"].sessions
    shift = -boundary % ref.TEST
    if shift != HOLD//2:
        raise ValueError("unexpected rotation boundary")
    periods["bridge"] = replace(
        periods["bridge"], end=dates[boundary+shift-1],
        sessions=periods["bridge"].sessions+shift,
    )
    periods["recent"] = replace(
        periods["recent"], start=dates[boundary+shift],
        sessions=periods["recent"].sessions-shift,
    )
    return periods


def rank_period(con, days, pairs, candidates, *, partial, recheck=False):
    history = [d for d, in con.execute("SELECT trade_date FROM sessions ORDER BY 1").fetchall()]
    if history[-len(days):] != days:
        raise ValueError("unexpected rotation test grid")
    first = schedule.training_slices(history, 0, size=len(days))[0][0]
    if not partial:
        available = [d for d, in con.execute(
            "SELECT DISTINCT trade_date FROM panel ORDER BY trade_date",
        ).fetchall()]
        size = len(days) + LONG_TRAIN + 60
        if available[-size:] != history[-size:]:
            raise ValueError("incomplete rotation history")
    if not pairs or any(not 0 <= f <= i < min(f+ref.TEST, len(days)) for f, i in pairs):
        raise ValueError("lookahead or stale ranking")
    fits, decisions, policy, checks = schedule.train_grid(
        con, history, candidates, {f for f, _ in pairs}, size=len(days), recheck=recheck,
    )
    models = MultiFactorStrategy(top_n=rotation.N, allowed_security_types={"stock"})
    rankings, switches = {}, []
    for i, batch in groupby(sorted(pairs, key=lambda x: (x[1], x[0])), key=lambda x: x[1]):
        day = days[i]
        style = dual.relative_style(con, day)
        switches.append((day, style))
        cache = {}
        for epoch, _ in batch:
            if not decisions[epoch]["train_end"] < days[epoch] <= day:
                raise ValueError("rotation model not available at close")
            rankings[epoch, i] = schedule.ranks(
                con, day, fits[epoch], models, style["switch"], cache=cache,
            )
    return rankings, dict(
        first_training=first, training=decisions, **({"rechecks": checks} if recheck else {}),
        style_sha256=replay.digest(switches), switches=[d for d, q in switches if q["switch"]],
        rankings_sha256=replay.digest([(k, asdict(rankings[k])) for k in sorted(rankings)]),
    ), policy


def prepare(con, store, sample, *, synchronous_grid=False, recheck=False):
    if recheck and not synchronous_grid:
        raise ValueError("gate rechecks require synchronous grid")
    full = sample == "full"
    begin = ref.PERIODS["earliest" if full else "recent"]
    end = ref.PERIODS["recent"].end
    history = begin.history-timedelta(days=270)
    replay.prepare_market(con, store, ref.RELEASE, history, end)
    days = [d for d, in con.execute(
        "SELECT trade_date FROM sessions WHERE trade_date>=? ORDER BY 1", [begin.start],
    ).fetchall()]
    periods = aligned_periods(days) if full else {"recent": begin}
    starts = (0,) if full and not synchronous_grid else tuple(range(HOLD))
    if synchronous_grid:
        # All synchronous refits and signals stay inside the aligned 60-day
        # blocks. Half-portfolio clocks can reach into a preceding block.
        pairs = {(schedule.anchor(i % HOLD, i), i) for i in range(len(days))}
    else:
        pairs = rotation.required_rankings(starts, len(days))
    offset, config, rankings, info, slices = 0, None, {}, {}, []
    for number, (label, period) in enumerate(periods.items()):
        first, identity, section, terms, specs, _ = risk.prepare_period(
            con, store, period, attached=True,
        )
        test = section[LONG_TRAIN:]
        if test != days[offset:offset+period.sessions] or (config is not None and terms != config):
            raise ValueError("rotation period or execution contract changed")
        config = terms
        local = {(f-offset, i-offset) for f, i in pairs if offset <= i < offset+len(test)}
        ranking, detail, policy = rank_period(
            con, test, local, specs, partial=label == "earliest", recheck=recheck,
        )
        if label == "earliest":
            detail["warmup"] = earliest.warmup(con, section)
        if synchronous_grid:
            breadth = risk.signal_breadth(con, test)
            detail["breadth"] = [
                (d, breadth[d]["positive"], breadth[d]["observed"]) for d in test
            ]
        detail.update(
            start=test[0], end=test[-1], control_sha256=identity, offset=offset,
            calendar_sha256=replay.digest(section),
        )
        info[label] = detail
        rankings.update({(f+offset, i+offset): row for (f, i), row in ranking.items()})
        offset += len(test)
        if full:
            slices.append(study.preserve_panel(con, number, period))
        if replay.control_digest(con, first, period.end) != identity:
            raise ValueError("training input changed")
    if offset != len(days) or set(rankings) != pairs:
        raise ValueError("incomplete clocks")
    if full:
        replay.set_market_dates(con, history, end)
        source = " UNION ALL ".join(f"FROM {table}" for table in slices)
        con.execute(f"CREATE TEMP VIEW panel AS {source}")
        con.execute("CREATE TEMP VIEW label_bars AS SELECT symbol,trade_date,amount FROM panel")
    return days, starts, rankings, config, info, policy, history

def evaluate_start(con, days, config, rankings, markets, start, *, full, on_progress):
    def groups():
        for name in rotation.TRIALS:
            path, windows, info = rotation.path(days, config, rankings, name, start)
            yield {
                name: path,
                name+rotation.SUFFIX: rotation.with_common_budget(path, days, rankings, start),
            }, windows, info

    return evaluate_groups(
        con, days, markets, start, groups(), rotation.EDGES, full=full, on_progress=on_progress,
    )


def evaluate_groups(con, days, markets, start, groups, edges, *, full, on_progress):
    """Keep one set of market inputs per list. Never share a portfolio or a ledger."""
    entries, snapshots = {}, {}
    def record_account(name, path, info, reports):
        if name in entries:
            raise ValueError("duplicate account name")
        entries[name] = dict(
            **info, targets_sha256=gates.target_digest(path.signals),
            signals_sha256=replay.digest(path.signals), scenarios={},
        )
        for sc, record in reports.items():
            history = record.pop("execution_diagnostics", None)
            if "blocked" not in record:
                if history is None or list(history.dates) != days:
                    raise ValueError("rotation ledger lost days")
                snapshots[name, sc] = history
            row = gates.compact(record)
            for key in (
                "trades_sha256", "execution_events_sha256", "fees", "dividend_tax",
                "capacity", "invested_days", "trades", "explicit_fees", "slippage",
                "annual", "missing_marks", "unknown_industry", "held_actions", "daily_equity",
            ):
                if key in record:
                    row[key] = record[key]
            audit = record["status_audit"]
            row.update(
                origins=audit.get("fill_band_origins"), audit_sha256=replay.digest(audit),
                blocked_attempts=audit.get("blocked_attempts"),
            )
            if full and "blocked" not in row:
                row.update(
                    segments=exposure.segments(history.equity),
                    periods=record["periods"],
                )
            entries[name]["scenarios"][sc] = row
        if on_progress:
            on_progress(start, name, reports["adjacent"].get("total"))

    for variants, windows, info in groups:
        reports = portfolios.evaluate_budgets(
            con, variants, windows, scenarios=gates.SCENARIOS, markets=markets,
            batch_size=study.BATCH, include_equity=full, signal_offset=start,
            measure_execution=effects.ledger,
        )
        for account, variant in variants.items():
            record_account(account, variant, info, reports[account])
        del reports
        if full:
            gc.collect()
    paired = {}
    for base, trial in edges:
        key = f"{trial}_vs_{base}"
        paired[key] = {}
        for sc in gates.SCENARIOS:
            b, a = (entries[k]["scenarios"][sc] for k in (base, trial))
            if "blocked" in a or "blocked" in b:
                paired[key][sc] = dict(blocked=[b.get("blocked"), a.get("blocked")])
                continue
            paired[key][sc] = dict(
                return_delta=a["total"]-b["total"],
                drawdown_delta=a["drawdown"]-b["drawdown"],
                turnover_delta=a["two_sided_turnover"]-b["two_sided_turnover"],
                **effects.paired(snapshots[base, sc], snapshots[trial, sc], markets, start),
            )
    return dict(entries=entries, paired=paired)


def aggregate(blocks):
    """Retain blocked pairs in the denominator. Each start remains equally weighted."""
    def sample(group, key, sc, metric):
        values = []
        for block in blocks:
            item = block[group][key]
            row = (item["scenarios"] if group == "entries" else item)[sc]
            if "blocked" in row:
                values.append(None)
                continue
            for sub in metric.split("."):
                row = row[sub]
            values.append(row)
        return schedule.distribution(values)

    aggregate = {}
    for group, metrics in (
        ("entries", ("total", "drawdown", "average_exposure", "trades", "two_sided_turnover")),
        ("paired", (
            "return_delta", "drawdown_delta", "relative", "complete_relative",
            "days.excluding_three", "trading_days.excluding_three",
            "cycles.excluding_one", "cycles.excluding_three",
            "residuals.csi300.relative", "residuals.stock_mean.relative",
            "residuals.csi300.excluding_three", "residuals.stock_mean.excluding_three",
            "exposure_difference", "prior_shared_names", "prior_weight_overlap",
        )),
    ):
        aggregate[group] = {
            name: {
                sc: {metric: sample(group, name, sc, metric) for metric in metrics}
                for sc in gates.SCENARIOS
            }
            for name in blocks[0][group]
        }
    return aggregate


def run(sample, *, summary=False, on_progress=None):
    if sample not in SAMPLES:
        raise ValueError("unexpected rotation sample")
    store = replay.WarmLayerStore()
    files = replay.verified_files(store, ref.RELEASE)
    with duckdb.connect(config={
        "threads": 4, "memory_limit": "5GB", "max_temp_directory_size": "0B",
    }) as con:
        days, starts, ranking, config, info, policy, history = prepare(con, store, sample)
        con.execute("SET threads=2; SET memory_limit='1900MB'")
        markets = load_markets(con, days)
        control = replay.control_digest(con, history, days[-1])
        blocks = [
            evaluate_start(
                con, days, config, ranking, markets, p, full=sample == "full",
                on_progress=on_progress,
            )
            for p in starts
        ]
        if control != replay.control_digest(con, history, days[-1]) or markets != load_markets(
            con, days,
        ):
            raise ValueError("paired replay inputs changed")
    if files != replay.verified_files(store, ref.RELEASE):
        raise ValueError("warm inputs changed")
    ranking_contract = study.account_contract("style")
    for field in ("target_budget", "rejection_multiplier", "calendar"):
        del ranking_contract[field]
    result = dict(
        policy="matched_stock_rotation_v1", sample=sample, seed_contract_run=94,
        sessions=len(days), start=days[0], end=days[-1], starts=starts,
        ranking_contract=ranking_contract, calendar="paired_clocks",
        release=ref.RELEASE, factor_version=VERSION,
        calendar_sha256=replay.digest(days), market_sha256=replay.digest(files),
        control_sha256=control, status_policy=ref.STATUS_POLICY,
        adjacent_policy=gates.ADJACENT_SCENARIO_VERSION, band_rule_version=ref.BAND_RULE_VERSION,
        primary=risk.CANDIDATE.contract(LONG_TRAIN), secondary=policy.to_snapshot(),
        fixed_specs=[asdict(s) for s in ref.BALANCED],
        execution={k: config[k] for k in (
            "initial_cash", "top_n", "rebalance_interval", "signal_lag", "lot_size",
            "portfolio_constraints", "fee_model_version", *FEE_RATES,
        )},
        markets={k: v.summary() for k, v in markets.items()},
        variants=rotation.ACCOUNTS, comparisons=rotation.EDGES, distribution=aggregate(blocks),
        budgets={
            "full": dict(accounts=rotation.TRIALS, accepted=Decimal(1), rejected=Decimal(1)),
            "reject30": dict(
                accounts=[k+rotation.SUFFIX for k in rotation.TRIALS],
                model="secondary_v2", refit="start + 60k", accepted=Decimal(1),
                rejected=Decimal("0.30"),
            ),
        },
        historical_reuse=True, research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, unmodeled_equity_conversion=True,
    )
    if not summary:
        result.update(blocks=blocks, training=info, dates=days)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sample", choices=SAMPLES, required=True)
    parser.add_argument("--summary", action="store_true")
    args = parser.parse_args()
    print(json.dumps(run(args.sample, summary=args.summary), sort_keys=True, default=str))
