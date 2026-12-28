"""Cross-check two stock lists and five exposure rules on every regular calendar."""

import argparse
import gc
import json
from collections import Counter
from dataclasses import asdict, replace
from decimal import ROUND_HALF_EVEN, Decimal

import duckdb

from scripts.research import (
    compare_stock_candidate_risk as risk,
    compare_stock_exposure_rules as exposure,
    compare_stock_gate_effects as gates,
    compare_stock_risk_filters as ref,
    compare_stock_rotation as clocks,
    replay_dynamic_stock_pool as replay,
    stock_rotation as rotation,
    validate_stock_continuity as study,
    validate_stock_schedule as schedule,
)
from scripts.research.continuous_stock_replay import FEE_RATES, StockWindow
from scripts.research.dynamic_stock_universe import VERSION
from scripts.research.stock_market_alignment import load_markets
from scripts.research.stock_training_labels import HOLD, LONG_TRAIN

D = Decimal
CENTRAL = D("0.65")
QUANTUM = D("0.00000001")
GROUPS = ("baseline", "style")
RULES = ("reject30", "full", "fixed65", "wide30", "linear")
ACCOUNTS = tuple(f"{group}_{rule}" for group in GROUPS for rule in RULES)
EDGES = (
    *((f"baseline_{rule}", f"style_{rule}") for rule in RULES),
    *(
        (f"{group}_{a}", f"{group}_{b}")
        for group in GROUPS
        for a, b in (
            ("full", "reject30"), ("reject30", "fixed65"),
            ("reject30", "wide30"), ("reject30", "linear"),
            ("fixed65", "wide30"), ("fixed65", "linear"),
        )
    ),
)


def budgets(passed, positive, observed):
    """The denominator is the valid signal-close cross section, even after a rejection."""
    if (
        type(passed) is not bool or type(positive) is not int or type(observed) is not int
        or not 0 <= positive <= observed or not observed
    ):
        raise ValueError("invalid breadth or training decision")
    low, full = exposure.LOW, exposure.ONE
    linear = (low + (full-low)*(observed-positive)/observed).quantize(
        QUANTUM, rounding=ROUND_HALF_EVEN,
    )
    return dict(
        reject30=full if passed else low,
        full=full,
        fixed65=CENTRAL if passed else low,
        wide30=full if passed and 2*positive < observed else low,
        linear=linear if passed else low,
    )


def observations(days, info, rankings):
    """Verify the local training intervals against one unbroken global clock."""
    if len(days) != sum(exposure.LENGTHS) or days != sorted(set(days)):
        raise ValueError("invalid calendar")
    by_date = {}
    for block in info.values():
        offset = block["offset"]
        for i, (day, positive, observed) in enumerate(block["breadth"], offset):
            if i >= len(days) or days[i] != day or day in by_date:
                raise ValueError("out of order or duplicate breadth")
            f = schedule.anchor(i % HOLD, i)
            epoch = f-offset
            if epoch < 0 or epoch not in block["training"] or (f, i) not in rankings:
                raise ValueError("missing synchronous fit")
            fit = block["training"][epoch]
            gate = rankings[f, i].gate
            cutoff = fit["train_end"]
            if (
                fit["secondary"] != ("pass" if gate else "exit")
                or not cutoff < days[f] <= day or (f and cutoff != days[f-1])
            ):
                raise ValueError("stale, shifted or inconsistent refit")
            by_date[day] = dict(
                day=day, refit=days[f], cutoff=cutoff, positive=positive, observed=observed,
                passed=gate, switch=rankings[f, i].switch,
                amounts=budgets(gate, positive, observed),
            )
    if list(by_date) != days or len(rankings) != len(days):
        raise ValueError("incomplete synchronous grid")
    return by_date


def paths(days, config, rankings, observed, start):
    """One ordered exit/entry stream per list. Only positive target weights vary."""
    if (
        config["signal_lag"] != 1 or config["top_n"] != rotation.N
        or config["rebalance_interval"] != HOLD
    ):
        raise ValueError("unexpected execution contract")
    ticks = rotation.clock("sync", start, len(days))
    dates = days[start::HOLD]
    if len(ticks) != len(dates) or len({t.refit for t in ticks}) != 37:
        raise ValueError("unexpected phase calendar")
    windows = []
    wanted = set(dates)
    for j in range(0, len(days), ref.TEST):
        span = days[j:j+ref.TEST]
        windows.append(StockWindow(config, span, [d for d in span if d in wanted], [], []))
    baskets = {group: {} for group in GROUPS}
    for t, d in zip(ticks, dates, strict=True):
        row = rankings[t.refit, t.observation]
        observation = observed[d]
        if (
            days[t.session] != d or observation["refit"] != days[t.refit]
            or observation["passed"] != row.gate or observation["switch"] != row.switch
        ):
            raise ValueError("out of sync budget")
        for group in GROUPS:
            basket, _ = schedule.choose(row, group)
            expected = observation["amounts"]["reject30" if group == "baseline" else "full"]
            if len(basket) != rotation.N or set(basket.values()) != {expected/rotation.N}:
                raise ValueError("unexpected reference basket")
            baskets[group][d] = basket
    variants = {}
    for group in GROUPS:
        reference = study.continuous_path(baskets[group], windows)
        for rule in RULES:
            # The reference contains all historical exits, including zero targets.
            variants[f"{group}_{rule}"] = replace(reference, signals=[
                replace(s, target_weight=observed[s.signal_date]["amounts"][rule]/rotation.N)
                if s.target_weight else s for s in reference.signals
            ])
    return variants, windows


def evaluate_start(con, days, config, rankings, observed, markets, start, on_progress):
    variants, windows = paths(days, config, rankings, observed, start)
    groups = [
        (
            {f"{group}_{r}": variants[f"{group}_{r}"] for r in RULES},
            windows, dict(source=group),
        ) for group in GROUPS
    ]
    result = clocks.evaluate_groups(
        con, days, markets, start, groups, EDGES, full=True, on_progress=on_progress,
    )
    dates = days[start::HOLD]
    result.update(
        first_signal=dates[0], last_signal=dates[-1], signal_count=len(dates),
        last_has_next=dates[-1] < days[-1],
        states=dict(Counter(
            ("pass" if observed[d]["passed"] else "reject")
            + ("_narrow" if 2*observed[d]["positive"] < observed[d]["observed"] else "_wide")
            for d in dates
        )),
        rules={
            r: dict(
                average_target=sum(observed[d]["amounts"][r] for d in dates)/len(dates),
                budget_sha256=replay.digest([(d, observed[d]["amounts"][r]) for d in dates]),
            ) for r in RULES
        },
    )
    for entry in result["entries"].values():
        for report in entry["scenarios"].values():
            if "periods" in report:
                report["periods_sha256"] = replay.digest(report.pop("periods"))
    return result


def run(*, summary=False, on_progress=None):
    store = replay.WarmLayerStore()
    files = replay.verified_files(store, ref.RELEASE)
    with duckdb.connect(config={
        "threads": 4, "memory_limit": "5GB", "max_temp_directory_size": "0B",
    }) as con:
        days, starts, ranks, config, info, policy, history = clocks.prepare(
            con, store, "full", synchronous_grid=True,
        )
        con.execute("SET threads=2; SET memory_limit='1900MB'")
        observed = observations(days, info, ranks)
        markets = load_markets(con, days)
        control = replay.control_digest(con, history, days[-1])
        blocks = []
        for i in starts:
            blocks.append(evaluate_start(
                con, days, config, ranks, observed, markets, i, on_progress,
            ))
            gc.collect()
        if control != replay.control_digest(con, history, days[-1]) or markets != load_markets(
            con, days,
        ):
            raise ValueError("synchronous study inputs changed")
    if files != replay.verified_files(store, ref.RELEASE):
        raise ValueError("warm release changed")
    if tuple(starts) != tuple(range(HOLD)) or any(
        tuple(b["entries"]) != ACCOUNTS for b in blocks
    ):
        raise ValueError("missing phase or account")
    lists = {}
    for group in GROUPS:
        lists[group] = study.account_contract(group)
        for field in ("target_budget", "rejection_multiplier", "calendar"):
            lists[group].pop(field, None)
    result = dict(
        policy="synchronous_stock_breadth_v1", seed_contract_run=94, factor_version=VERSION,
        sessions=len(days), start=days[0], end=days[-1], starts=starts,
        release=ref.RELEASE, market_sha256=replay.digest(files), control_sha256=control,
        calendar_sha256=replay.digest(days), status_policy=ref.STATUS_POLICY,
        adjacent_policy=gates.ADJACENT_SCENARIO_VERSION, band_rule_version=ref.BAND_RULE_VERSION,
        primary=risk.CANDIDATE.contract(LONG_TRAIN), secondary=policy.to_snapshot(),
        fixed_specs=[asdict(s) for s in ref.BALANCED], source_contracts=lists,
        execution={k: config[k] for k in (
            "initial_cash", "top_n", "rebalance_interval", "signal_lag", "lot_size",
            "portfolio_constraints", "fee_model_version", *FEE_RATES,
        )},
        markets={k: v.summary() for k, v in markets.items()},
        calendar=dict(refit=ref.TEST, rebalance=HOLD, accounting_blocks=exposure.LENGTHS),
        variants=ACCOUNTS, comparisons=EDGES, distribution=clocks.aggregate(blocks),
        budgets=dict(
            secondary_rejected=exposure.LOW, exception="full", rules=RULES,
            variable="positive_continuous_momentum_60_fraction_at_signal_close",
            wide30="0.30 if 2*positive >= observed else 1", fixed65=CENTRAL,
            linear="0.30 + 0.70*(observed-positive)/observed", quantum=QUANTUM,
            rounding=ROUND_HALF_EVEN,
        ),
        historical_reuse=True, research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, unmodeled_equity_conversion=True,
    )
    if not summary:
        # Daily equity is retained only for the main scenario, to verify the
        # paired return factors and the sensitivity to concentrated gains.
        result.update(dates=days, training=info, blocks=blocks)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summary", action="store_true")
    args = parser.parse_args()
    print(json.dumps(run(summary=args.summary), sort_keys=True, default=str))
