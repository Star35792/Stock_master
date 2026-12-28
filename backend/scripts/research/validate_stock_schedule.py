"""Trading-calendar sensitivity on the most recent four fixed 60-session blocks.

Vary the date of refitting separately from ranking at the close. Always submit
the resulting portfolio on the next tradable day. No delayed fills are moved back.
"""

import argparse
import json
from dataclasses import asdict, dataclass, replace
from datetime import timedelta
from decimal import Decimal
from statistics import median

import duckdb

from app.strategies import MultiFactorStrategy
from scripts.research import (
    compare_stock_candidate_risk as risk,
    compare_stock_dual_rankings as dual,
    compare_stock_factor_portfolios as portfolios,
    compare_stock_gate_effects as gates,
    compare_stock_risk_filters as ref,
    replay_dynamic_stock_pool as replay,
    validate_stock_continuity as study,
)
from scripts.research.continuous_stock_replay import FEE_RATES, StockWindow
from scripts.research.dynamic_stock_universe import VERSION, daily_ics, rank_day
from scripts.research.stock_market_alignment import load_markets
from scripts.research.stock_training_labels import HOLD, LONG_TRAIN, fit

HALF = HOLD // 2
N = dual.SIZE
ACCOUNTS = ("baseline", "split", "style")
CROSSES = ((0, HALF), (HALF, 0))
INITIAL = HALF - ref.TEST


@dataclass(frozen=True)
class Ranking:
    long: tuple
    short: tuple
    fixed: tuple
    v2: tuple
    gate: bool
    switch: bool


def anchor(training_phase, session):
    """Latest available fit. For training phase 10, session 0 uses refit -50."""
    if not 0 <= training_phase < HOLD or session < 0:
        raise ValueError("invalid phase or observation")
    return training_phase + (session-training_phase) // ref.TEST * ref.TEST


def training_slices(history, offset, *, size=ref.PERIODS["recent"].sessions):
    start = len(history) - size + offset
    if start < LONG_TRAIN + 60 or start >= len(history):
        raise ValueError("insufficient historical prices before refit")
    return history[start-LONG_TRAIN:start], history[start-ref.TRAIN:start]


def train(con, history, specs, offsets, *, size=ref.PERIODS["recent"].sessions):
    fits, reports, policy, _ = train_grid(con, history, specs, offsets, size=size)
    return fits, reports, policy


def train_grid(con, history, specs, offsets, *, size, recheck=False):
    """Optionally fit the short gate on every close. Never use those extra fits to rank."""
    if recheck and (min(offsets) != 0 or max(offsets) >= size):
        raise ValueError("recheck requires anchored synchronous training")
    first = training_slices(history, min(offsets), size=size)[0][0]
    last = training_slices(history, max(offsets), size=size)[0][-1]
    long_ics = daily_ics(con, first, last)
    short_start = training_slices(history, min(offsets), size=size)[1][0]
    short_end = history[-2] if recheck else last
    short_ics = daily_ics(con, short_start, short_end, horizon=HOLD)
    policy = ref.build_training_selection_policy("training_ic_v2", ic_horizon=HOLD)
    fits, reports, checks = {}, {}, {}
    for epoch in range(size) if recheck else sorted(offsets):
        a, b = training_slices(history, epoch, size=size)
        short, secondary = dual.fit_short(specs, short_ics, b, policy)
        counts = secondary["counts"]
        if not counts or any(not n or n > ref.TRAIN-HOLD for n in counts.values()):
            raise ValueError("incomplete mature label evidence")
        if recheck:
            if (
                secondary["train"] != [b[0], b[-1]] or secondary["last_start"] != b[-1-HOLD]
                or secondary["horizon"] != HOLD or set(counts) != {s.factor_name for s in specs}
                or secondary["gate"] != ("pass" if short else "exit")
            ):
                raise ValueError("bad short evidence or label cutoff")
            checks[epoch] = dict(
                start=b[0], end=b[-1], last_start=b[-1-HOLD], passed=bool(short),
                minimum=min(counts.values()), maximum=max(counts.values()),
                sha256=replay.digest(secondary),
            )
            if epoch not in offsets:
                continue
        long, primary = fit(specs, {"close1": long_ics}, a, risk.CANDIDATE)
        if any(not n or n > LONG_TRAIN-1 for n in primary["observations"].values()):
            raise ValueError("incomplete mature label evidence")
        fits[epoch] = (long, short)
        reports[epoch] = dict(
            train_start=a[0], train_end=a[-1], primary=primary["gate"],
            secondary=secondary["gate"], sha256=replay.digest([primary, secondary]),
        )
    return fits, reports, policy, checks


def ranks(con, day, fitted, top, switch, *, cache=None):
    long, short = fitted
    # Optional cache belongs to a single close. Include the date in the key
    # to keep rankings isolated if a caller reuses it on another close.
    if cache is None:
        cache = {}

    def ranked(specs):
        key = day, tuple(specs)
        if key not in cache:
            cache[key] = rank_day(con, specs, day, top).ranked
        return cache[key]

    def eligible(raw):
        return tuple(s for s in raw if s.endswith(dual.VENUES))[:2*N]

    v2 = ranked(short or ref.BALANCED)
    return Ranking(
        eligible(ranked(long or ref.BALANCED)), eligible(v2), eligible(ranked(ref.BALANCED)),
        tuple(v2[:N]), bool(short), switch,
    )


def choose(row, strategy, kept=frozenset()):
    """Partition a full first basket by alternating within each source ranking."""
    if strategy not in ACCOUNTS or len(kept) not in (0, N//2):
        raise ValueError("invalid rolling basket")
    if strategy == "baseline":
        if kept or len(set(row.v2)) != N:
            raise ValueError("invalid v2 basket")
        return dict.fromkeys(row.v2, Decimal("0.05") if row.gate else Decimal("0.015")), set()
    a, b = row.long, row.short
    if strategy == "style" and row.switch:
        a = b = row.fixed
    seats = (N-len(kept)) // 2
    left = [s for s in a if s not in kept][:seats]
    taken = set(left) | kept
    right = [s for s in b if s not in taken][:seats]
    selected = taken | set(right)
    if len(selected) != N or not all(s.endswith(dual.VENUES) for s in selected):
        raise ValueError("insufficient distinct SH/SZ targets")
    next_kept = set(left + right if kept else left[::2] + right[::2])
    if len(next_kept) != N//2 or kept & next_kept:
        raise ValueError("invalid retained half")
    return dict.fromkeys(selected, Decimal("0.05")), next_kept


def phase_paths(days, config, rankings, strategy, training_phase, signal_phase, *, stagger=False):
    if (
        len(days) != 4 * ref.TEST or days != sorted(set(days)) or not 0 <= signal_phase < HOLD
        or config["signal_lag"] != 1 or config["top_n"] != N
        or config["rebalance_interval"] != HOLD
    ):
        raise ValueError("invalid phase calendar or contract")
    if stagger and (
        strategy == "baseline" or training_phase != signal_phase or signal_phase >= HALF
    ):
        raise ValueError("invalid two-phase rotation")
    stride = HALF if stagger else HOLD
    date_grid = days[signal_phase::stride]
    baskets, kept_by_day, epochs = {}, {}, {}
    kept = set()
    for i in range(signal_phase, len(days), stride):
        d = days[i]
        phase = i % HOLD if stagger else training_phase
        epoch = anchor(phase, i)
        if kept:
            kept_by_day[d] = kept
        baskets[d], next_kept = choose(rankings[epoch, i], strategy, kept)
        if stagger:
            kept = next_kept
        epochs[d] = epoch
    # Valuation never shifts or drops the cash period. Actual signal dates
    # shift inside the common blocks and can include a final unfilled signal.
    config = {**config, "rebalance_interval": stride}
    windows = []
    for i in range(0, len(days), ref.TEST):
        span = days[i:i+ref.TEST]
        windows.append(StockWindow(config, span, [d for d in span if d in baskets], [], []))
    if [d for w in windows for d in w.dates] != date_grid:
        raise ValueError("phase drift")
    return study.continuous_path(baskets, windows), windows, kept_by_day, list(epochs.values())


def execution_summary(result, days, last, kept):
    """earliest_settlement is the next open session, not a fill or cash settlement."""
    points = result.equity_curve
    if [p.trade_date for p in points] != days:
        raise ValueError("shifted account lost valuation days")
    retained = [t for t in result.trades if t.symbol in kept.get(t.signal_date, ())]
    first = days.index(last) + 1
    return dict(
        last_signal=last, earliest_settlement=days[first] if first < len(days) else None,
        last_fills=sum(t.signal_date == last for t in result.trades),
        last_unknown_attempts=sum(
            e.signal_date == last and e.reason == "status:unknown"
            and e.status in {"retry_scheduled", "blocked_final"} for e in result.execution_events
        ),
        retained_fills=len(retained),
        retained_notional=sum((t.quantity*t.fill_price for t in retained), Decimal()),
        ending_exposure=points[-1].market_value / points[-1].total_equity,
        post_start_return=(
            points[-1].total_equity / points[HOLD-1].total_equity - 1
            if result.trades else None
        ),
    )


def evaluate(con, days, config, markets, rankings, name, fit_phase, signal_phase, *, stagger=False):
    path, windows, kept, epochs = phase_paths(
        days, config, rankings, name, fit_phase, signal_phase, stagger=stagger,
    )
    last = path.signals[-1].signal_date
    reports = portfolios.evaluate(
        con, path, windows, markets=markets, scenarios=gates.SCENARIOS,
        measure_execution=lambda r: execution_summary(r, days, last, kept),
    )
    reduced = {}
    for k, record in reports.items():
        compact = gates.compact(record)
        for field in ("execution_diagnostics", "trades_sha256", "execution_events_sha256",
                      "capacity", "trades", "periods", "fees", "dividend_tax", "invested_days"):
            if field in record:
                compact[field] = record[field]
        audit = record["status_audit"]
        compact.update(
            origins=audit.get("fill_band_origins"), blocked_attempts=audit.get("blocked_attempts"),
            audit_sha256=replay.digest(audit),
        )
        reduced[k] = compact
    return dict(
        account=name, fit_phases=[fit_phase, fit_phase+HALF] if stagger else [fit_phase],
        signal_phase=signal_phase, stagger=stagger,
        interval=HALF if stagger else HOLD, epochs=epochs, first_signal=path.signals[0].signal_date,
        targets_sha256=gates.target_digest(path.signals),
        signals_sha256=replay.digest(path.signals),
        kept_sha256=replay.digest([(d, sorted(v)) for d, v in kept.items()]),
        scenarios=reduced,
    )


def distribution(values):
    """Share identical dates. Use the median of the lower half for Q1."""
    sample = sorted(Decimal(x) for x in values if x is not None)
    return dict(
        valid=len(sample), blocked=len(values)-len(sample), positive=sum(x > 0 for x in sample),
        worst=sample[0] if sample else None,
        q1=median(sample[:len(sample)//2]) if len(sample) >= 2 else None,
        median=median(sample) if sample else None, best=sample[-1] if sample else None,
    )


def paired(left, right, key):
    if "blocked" in left or "blocked" in right:
        return None
    if key == "post_start_return":
        return left["execution_diagnostics"][key] - right["execution_diagnostics"][key]
    return left[key] - right[key]


def absolute_distributions(entries, name, scenario, *, rotate=False):
    prefix = f"rotate_{name}" if rotate else name
    group = [
        entries[f"{prefix}_{p}"]["scenarios"][scenario]
        for p in range(HALF if rotate else HOLD)
    ]
    return {
        key: distribution([row[key] if "blocked" not in row else None for row in group])
        for key in ("total", "average_exposure", "drawdown", "trades")
    }


def comparisons(entries, name, scenario):
    """Keep unavailable pairs in the denominator. No inference of independent samples."""
    matches = []
    for p in range(HOLD):
        a = entries[f"{name}_{p}"]["scenarios"][scenario]
        b = entries[f"baseline_{p}"]["scenarios"][scenario]
        matches.append((a, b))
    stats = {
        key: distribution([paired(a, b, key) for a, b in matches])
        for key in ("total", "drawdown", "post_start_return")
    }
    for j in (0, HALF):
        stats[f"rotation_vs_offset_{j}"] = distribution([
            paired(entries[f"rotate_{name}_{p}"]["scenarios"][scenario], matches[p+j][0], "total")
            for p in range(HALF)
        ])
    grid = [
        entries[k]["scenarios"][scenario] for k in (
            f"{name}_0", f"cross_{name}_0_{HALF}", f"cross_{name}_{HALF}_0", f"{name}_{HALF}",
        )
    ]
    stats["interaction"] = (
        None if any("blocked" in row for row in grid)
        else (grid[3]["total"]-grid[1]["total"]) - (grid[2]["total"]-grid[0]["total"])
    )
    return stats


def prepare(con, store):
    recent = ref.PERIODS["recent"]
    period = replace(recent, history=recent.history-timedelta(days=75))
    start, identity, days, config, specs, _ = risk.prepare_period(con, store, period)
    history = [d for d, in con.execute("SELECT trade_date FROM sessions ORDER BY 1").fetchall()]
    test = days[LONG_TRAIN:]
    if history[-period.sessions:] != test or len(test) != 4*ref.TEST:
        raise ValueError("unexpected evaluation span")
    # Each test session serves as a ranking day on exactly one of the
    # 20 matching grids. Two crossed cases isolate refit vs ranking date.
    pairs = {(anchor(i % HOLD, i), i) for i in range(len(test))}
    for f, s in CROSSES:
        pairs.update((anchor(f, i), i) for i in range(s, len(test), HOLD))
    offsets = {f for f, _ in pairs}
    if min(offsets) != INITIAL:
        raise ValueError("missing first prior model")
    first = training_slices(history, INITIAL)[0][0]
    sections = [d for d, in con.execute(
        "SELECT DISTINCT trade_date FROM panel ORDER BY trade_date",
    ).fetchall()]
    required = len(test) + LONG_TRAIN - INITIAL + 60
    if sections[-required:] != history[-required:]:
        raise ValueError("missing market cross-sections before or during evaluation")
    fits, training, policy = train(con, history, specs, offsets)
    top = MultiFactorStrategy(top_n=N, allowed_security_types={"stock"})
    styles = [dual.relative_style(con, d) for d in test]
    rankings = {
        (f, i): ranks(con, test[i], fits[f], top, styles[i]["switch"]) for f, i in sorted(pairs)
    }
    info = dict(
        history=start, first_training=first, control_sha256=identity,
        sessions_sha256=replay.digest(history), calendar_sha256=replay.digest(test),
        training=training, style_sha256=replay.digest(styles),
        style_switch_dates=[d for d, x in zip(test, styles, strict=True) if x["switch"]],
        primary=risk.CANDIDATE.contract(LONG_TRAIN), secondary=policy.to_snapshot(),
        fixed_specs=[asdict(s) for s in ref.BALANCED],
        execution={k: config[k] for k in (
            "initial_cash", "top_n", "rebalance_interval", "signal_lag", "lot_size",
            "portfolio_constraints", "fee_model_version", *FEE_RATES,
        )},
    )
    return test, rankings, config, info


def trials():
    for p in range(HOLD):
        for name in ACCOUNTS:
            yield f"{name}_{p}", name, p, p, False
    for f, s in CROSSES:
        for name in ACCOUNTS:
            yield f"cross_{name}_{f}_{s}", name, f, s, False
    for p in range(HALF):
        for name in ACCOUNTS[1:]:
            yield f"rotate_{name}_{p}", name, p, p, True


def run(*, summary=False, on_progress=None):
    store = replay.WarmLayerStore()
    files = replay.verified_files(store, ref.RELEASE)
    with duckdb.connect(config={
        "threads": 4, "memory_limit": "5GB", "max_temp_directory_size": "0B",
    }) as con:
        days, rankings, config, info = prepare(con, store)
        markets = load_markets(con, days)
        entries = {}
        for key, name, f, s, stagger in trials():
            row = evaluate(con, days, config, markets, rankings, name, f, s, stagger=stagger)
            entries[key] = row
            if on_progress:
                on_progress(key, row["scenarios"]["adjacent"].get("total"))
        if replay.control_digest(con, info["history"], days[-1]) != info["control_sha256"]:
            raise ValueError("control changed during schedule check")
        if markets != load_markets(con, days):
            raise ValueError("market changed during schedule check")
    if files != replay.verified_files(store, ref.RELEASE):
        raise ValueError("warm release changed")
    comparison = {
        name: {s: comparisons(entries, name, s) for s in gates.SCENARIOS}
        for name in ACCOUNTS[1:]
    }
    distributions = {
        prefix+name: {
            s: absolute_distributions(entries, name, s, rotate=bool(prefix))
            for s in gates.SCENARIOS
        }
        for prefix in ("", "rotate_") for name in (ACCOUNTS[1:] if prefix else ACCOUNTS)
    }
    if summary:
        del info["training"]
    else:
        info["entries"] = entries
    return dict(
        policy="stock_schedule_stress_v1", seed_contract_run=94, factor_version=VERSION,
        start=days[0], end=days[-1], post_start_anchor=days[HOLD-1], sessions=len(days),
        release=ref.RELEASE, market_sha256=replay.digest(files),
        contracts={k: {**study.account_contract(k), "calendar": "phase"} for k in ACCOUNTS},
        rotation=dict(
            first_keep="even_zero_based_per_ranking", refreshed_per_rank=N//4,
            retained=N//2, rebalance_all=True, own_refit_per_phase=True,
        ),
        status_policy=ref.STATUS_POLICY, adjacent_policy=gates.ADJACENT_SCENARIO_VERSION,
        band_rule_version=ref.BAND_RULE_VERSION,
        markets={k: v.summary() for k, v in markets.items()},
        accounts=len(entries), comparison=comparison, distributions=distributions,
        rotation_interval=HALF, **info,
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, unmodeled_equity_conversion=True,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summary", action="store_true")
    print(json.dumps(run(summary=parser.parse_args().summary), sort_keys=True, default=str))
