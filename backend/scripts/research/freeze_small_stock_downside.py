"""Freeze two full-section, point-in-time stock selections. No labels or account feedback."""

import argparse
import json
from collections import defaultdict
from decimal import Decimal as D
from functools import lru_cache
from pathlib import Path

import duckdb

from app.strategies import FactorScoreSpec, MultiFactorStrategy
from scripts.research import (
    challenge_small_stock_drawdown as risk,
    compare_stock_rejection_factors as study,
    compare_stock_risk_filters as ref,
    replay_dynamic_stock_pool as replay,
    replay_small_stock_continuous as carry,
    small_stock_account as small,
)
from scripts.research.dynamic_stock_universe import rank_day

RISKS = ("volatility_20", "downside_volatility_20")
LIQUIDITY = "liquidity_20"
SEATS, BAND = 8, 16
VERSION = "fixed-liquid-risk-main-v1"
PLAN = "eaacd55"


def twice_ranks(values):
    """Twice the zero-based mean rank. Use integer numerators until after sorting."""
    ordered = sorted(values, key=values.__getitem__)
    out, i = {}, 0
    while i < len(ordered):
        j = i+1
        while j < len(ordered) and values[ordered[j]] == values[ordered[i]]:
            j += 1
        for symbol in ordered[i:j]:
            out[symbol] = i+j-1
        i = j
    return out


def sections(rows, allowed):
    """The main-board and status masks only restrict membership AFTER scoring."""
    liquid, ordinary, downside = {}, {}, {}
    previous = None
    for symbol, amount, vol, negative in rows:
        if previous is not None and previous >= symbol:
            raise ValueError("duplicate or unordered cross-section")
        previous = symbol
        if amount is None and vol is None and negative is None:
            continue
        if (
            any(not isinstance(v, D) or not v.is_finite() for v in (amount, vol, negative))
            or amount <= 0 or vol < 0 or negative < 0
        ):
            raise ValueError("different coverage or invalid liquidity or risk metric")
        liquid[symbol], ordinary[symbol], downside[symbol] = amount, vol, negative
    sample = sorted(allowed & liquid.keys())
    if len(sample) < BAND:
        raise ValueError("insufficient eligible ranking coverage")
    high = twice_ranks(liquid)
    orders = {}
    for name, values in zip(RISKS, (ordinary, downside), strict=True):
        low = twice_ranks(values)
        # Shared denominator 4*(n-1) and the constant 2*(n-1) cancel in the comparison.
        scores = {s: high[s]-low[s] for s in high}
        orders[name] = sorted(sample, key=lambda s: (-scores[s], s))[:BAND]
    return orders, len(liquid), sample


def retain(ranking, previous):
    if (
        len(ranking) != BAND or len(set(ranking)) != BAND
        or len(previous) not in (0, SEATS) or len(set(previous)) != len(previous)
    ):
        raise ValueError("invalid prior targets or rank band")
    held = set(previous)
    kept = [s for s in ranking if s in held]
    fresh = [s for s in ranking if s not in held]
    return sorted((kept+fresh)[:SEATS])


def select_day(orders, memory, sequence):
    if set(orders) != set(RISKS) or sequence < 0:
        raise ValueError("asymmetric risk inputs or invalid session")
    targets = {}
    for name in RISKS:
        key = name, sequence % carry.HOLD
        previous = memory.get(key)
        if (previous is None) != (sequence < carry.HOLD) or (
            previous is not None and previous[0] != sequence-carry.HOLD
        ):
            raise ValueError("non-continuous 20-session target memory")
        targets[name] = retain(orders[name], previous[1] if previous else ())
    for name, chosen in targets.items():
        memory[name, sequence % carry.HOLD] = (sequence, tuple(chosen))
    return targets


def audit_rank(con, d, allowed, orders, count):
    """Re-evaluate at both ends of each segment via the project's strategy primitives."""
    model = MultiFactorStrategy(top_n=SEATS, allowed_security_types={"stock"})
    for name in RISKS:
        specs = [
            FactorScoreSpec(LIQUIDITY, ref.VERSION),
            FactorScoreSpec(name, ref.VERSION, higher_is_better=False),
        ]
        ranked = rank_day(con, specs, d, model)
        if len(ranked.scores) != count:
            raise ValueError("different rank population")
        # Recover the integral numerator before comparing. Decimal division in the
        # generic model can order exact ties differently at its last digit.
        compared = []
        for symbol, score in ranked.scores.items():
            if symbol not in allowed:
                continue
            numerator = score*(4*(count-1))
            rounded = numerator.to_integral_value()
            if abs(rounded-numerator) > D("1e-18"):
                raise ValueError("unexpected ranking precision")
            compared.append((-rounded, symbol))
        if orders[name] != [s for _, s in sorted(compared)[:BAND]]:
            raise ValueError("rank drift against strategy")


def segment(con, store, label, source, elapsed, memory):
    period = ref.PERIODS[label]
    replay.prepare_market(con, store, ref.RELEASE, period.history, period.end)
    control = replay.control_digest(con, period.history, period.end)
    if control != source["control_sha256"]:
        raise ValueError("changed market facts")
    dates = ref.period_days(con, period)
    days = dates[ref.TRAIN:]
    if (
        (elapsed and elapsed[-ref.TRAIN:] != dates[:ref.TRAIN])
        or [str(d) for d in days] != [day for day, pair in source["decisions"]]
    ):
        raise ValueError("non-contiguous history or session drift")
    ref.build_history(con, break_ambiguous_actions=True)
    main = lru_cache(maxsize=10000)(small.main_board)
    picks, checks = [], []
    counts = defaultdict(list)
    for i, d in enumerate(days):
        rows = con.execute("""
            SELECT symbol, liquidity_20, volatility_20, downside_volatility_20
            FROM panel WHERE trade_date = ? ORDER BY symbol
        """, [d]).fetchall()
        screens, digest, _ = ref.screens(con, d)
        allowed = {s for s in screens["normal"] if main(s)}
        orders, count, sample = sections(rows, allowed)
        if d == days[0] or d == days[-1]:
            audit_rank(con, d, allowed, orders, count)
        targets = select_day(orders, memory, len(elapsed)+i)
        picks.append((d, targets))
        overlap = len(set(targets[RISKS[0]]) & set(targets[RISKS[1]]))
        for key, value in (
            ("rated", count), ("eligible", len(sample)), ("common_targets", overlap),
        ):
            counts[key].append(value)
        checks.append((d, count, digest, replay.digest(sample), orders))
    if replay.control_digest(con, period.history, period.end) != control:
        raise ValueError("market changed during ranking")
    return days, dict(
        control_sha256=control, ranks_sha256=replay.digest(checks),
        targets_sha256=replay.digest(picks), selections=picks,
        counts={
            k: dict(low=min(v), high=max(v), total=sum(v)) for k, v in counts.items()
        },
    )


def run(decisions):
    frozen = risk.read_archive(decisions, carry.DECISIONS)
    store = replay.WarmLayerStore()
    files = replay.verified_files(store, ref.RELEASE)
    if (
        frozen["market_sha256"] != replay.digest(files) or frozen["release"] != ref.RELEASE
        or frozen["factor_version"] != ref.VERSION or (carry.HOLD, ref.TRAIN) != (20, 120)
    ):
        raise ValueError("unverified market release, factors or schedule")
    verified = carry.verify_status()
    elapsed, memory, reports = [], {}, {}
    for label in study.PERIODS:
        with duckdb.connect(config={
            "threads": 2, "memory_limit": "3GB", "max_temp_directory_size": "0B",
        }) as con:
            days, reports[label] = segment(
                con, store, label, frozen["periods"][label], elapsed, memory,
            )
            elapsed.extend(days)
    if (
        elapsed != verified or elapsed != carry.verify_status()
        or files != replay.verified_files(store, ref.RELEASE)
    ):
        raise ValueError("post-ranking calendar, status or market drift")
    return dict(
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, factor_version=ref.VERSION, version=VERSION,
        plan=PLAN, release=ref.RELEASE, market_sha256=replay.digest(files),
        decisions_sha256=carry.DECISIONS, calendar_sha256=replay.digest(elapsed),
        status_sha256=carry.STATUS, sessions=len(elapsed), seats=SEATS, band=BAND,
        interval=carry.HOLD, risks=RISKS, liquidity=LIQUIDITY, periods=reports,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--decisions", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(
        run(args.decisions.read_bytes()), default=str, sort_keys=True,
        ensure_ascii=False, separators=(",", ":"),
    ))
