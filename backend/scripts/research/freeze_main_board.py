"""Freeze the eligible main-board rank bands before looking at any portfolio result."""

import json
from collections import Counter
from datetime import date
from decimal import Decimal as D
from itertools import groupby
from pathlib import Path
from types import MappingProxyType

import duckdb

from scripts.research import (
    challenge_small_stock_drawdown as risk,
    compare_stock_rejection_factors as study,
    compare_stock_risk_filters as ref,
    freeze_small_stock_downside as old,
    main_board_eligibility as scope,
    replay_dynamic_stock_pool as replay,
    replay_small_stock_continuous as carry,
)

PLAN = "351fe34"
VERSION = "main-liquidity-low-volatility-20-v1"
CATALOG = "3739a94f8f774e88c335bf2dd554c72a14c0b02930dae8861fb1fd7e24a2585c"
SEATS, BAND = 8, 16
INTERVALS = (20, 60)
ARMS = ("half", "full", "trend", "spread")


def rank_day(day, universe, rows, *, check=False, observe=None):
    """Rows contain the raw observations, not ranks from a different trading universe."""
    eligible = {}
    exclusions = Counter()
    last = None
    for symbol, liquid, vol, trend, normal, treatment in rows:
        if last is not None and last >= symbol:
            raise ValueError("unordered or duplicate security day")
        last = symbol
        if not universe.admits(symbol, day):
            exclusions["outside"] += 1
        elif not normal or (treatment or "").strip().lower() not in {"normal", "none", ""}:
            exclusions["status"] += 1
        elif liquid is None or vol is None:
            exclusions["coverage"] += 1
        else:
            if (
                not all(isinstance(x, D) and x.is_finite() for x in (liquid, vol))
                or liquid <= 0 or vol < 0
                or (trend is not None and (not isinstance(trend, D) or not trend.is_finite()))
            ):
                raise ValueError("invalid factor observation")
            eligible[symbol] = liquid, vol, trend
    high = old.twice_ranks({s: v[0] for s, v in eligible.items()})
    low = old.twice_ranks({s: v[1] for s, v in eligible.items()})
    band = sorted(eligible, key=lambda s: (low[s] - high[s], s))[:BAND]
    if check:
        verify_rank(eligible, band)
    if observe is not None:
        observe(day, MappingProxyType(eligible), MappingProxyType(low), tuple(band))
    targets = []
    for s in band:
        momentum = eligible[s][2]
        targets.append((s, None if momentum is None else int(momentum > 0)))
    return targets, len(eligible), exclusions, replay.digest(list(eligible))


def verify_rank(eligible, band):
    """Independently verify averaged ties using DuckDB rank windows on the same population."""
    if not eligible:
        if band:
            raise ValueError("empty section with a rank band")
        return
    with duckdb.connect(config={"threads": 1}) as con:
        symbols = list(eligible)
        # Bind decimals as text to avoid any intermediate floating-point cast.
        amounts = [str(eligible[s][0]) for s in symbols]
        risks = [str(eligible[s][1]) for s in symbols]
        ranked = con.execute("""
            WITH observations AS (
                SELECT unnest(?) AS symbol, unnest(?)::DECIMAL(24,10) AS amount,
                       unnest(?)::DECIMAL(24,10) AS risk
            ), ranks AS (
                SELECT symbol,
                   2 * rank() OVER (ORDER BY amount) + count(*) OVER (PARTITION BY amount)
                   - 2 * rank() OVER (ORDER BY risk) - count(*) OVER (PARTITION BY risk) score
                FROM observations
            )
            SELECT symbol FROM ranks ORDER BY score DESC, symbol LIMIT ?
        """, [symbols, amounts, risks, BAND]).fetchall()
    if [s for s, in ranked] != band:
        raise ValueError("independent rank check failed")


def bands(con, days, universe, *, observe=None):
    """Use the daily status sources and exclude inconsistent warm-layer warning flags."""
    cursor = con.execute("""
        WITH status AS (
            SELECT symbol, trade_date,
                bool_and(coalesce(status='normal' AND length(trim(source_name))>0
                                  AND batch_id IS NOT NULL, false)) AS normal
            FROM control.market.security_status_event
            WHERE trade_date BETWEEN ? AND ? GROUP BY symbol, trade_date
        )
        SELECT p.trade_date,p.symbol,p.liquidity_20,p.volatility_20,p.momentum_60,
               s.normal,b.special_treatment_status
        FROM panel p LEFT JOIN status s USING (symbol,trade_date)
        JOIN market.daily_bar b USING (symbol,trade_date)
        WHERE p.trade_date BETWEEN ? AND ? AND b.adjust_type='none'
        ORDER BY p.trade_date,p.symbol
    """, [days[0], days[-1], days[0], days[-1]])
    stream = (row for chunk in iter(lambda: cursor.fetchmany(8192), []) for row in chunk)
    for day, group in groupby(stream, key=lambda row: row[0]):
        yield day, rank_day(
            day, universe, (row[1:] for row in group), check=day in (days[0], days[-1]),
            observe=observe,
        )


def segment(con, store, label, anchor, elapsed, *, observe=None):
    period = ref.PERIODS[label]
    replay.prepare_market(con, store, ref.RELEASE, period.history, period.end)
    universe = scope.catalog(con)
    control = replay.control_digest(con, period.history, period.end)
    if universe.sha256 != CATALOG or control != anchor["control_sha256"]:
        raise ValueError("different security reference data or market controls")
    calendar = ref.period_days(con, period)
    days = calendar[ref.TRAIN:]
    scope.verify_days(con, days)
    if (
        (elapsed and elapsed[-ref.TRAIN:] != calendar[:ref.TRAIN])
        or [str(d) for d in days] != [d for d, _ in anchor["decisions"]]
    ):
        raise ValueError("different calendar or training overlap")
    ref.build_history(con, break_ambiguous_actions=True)
    evidence, counts, tape = [], [], []
    removed = Counter()
    for d, (members, n, dropped, fingerprint) in bands(con, days, universe, observe=observe):
        tape.append((d, members))
        evidence.append((d, n, fingerprint, dropped))
        removed.update(dropped)
        counts.append(n)
    if (
        [d for d, _ in tape] != days or scope.catalog(con).sha256 != CATALOG
        or replay.control_digest(con, period.history, period.end) != control
    ):
        raise ValueError("incomplete section or changed source")
    return days, dict(
        tape=tape, tape_sha256=replay.digest(tape), eligible_sha256=replay.digest(evidence),
        control_sha256=control, minimum=min(counts), maximum=max(counts), rated=sum(counts),
        removed=removed, short_bands=sum(n < BAND for n in counts),
        unknown_trend=sum(flag is None for _, entries in tape for _, flag in entries),
    )


def select(entries, previous):
    """Keep the previous candidate names inside the band, irrespective of actual fills."""
    ranked = [s for s, _ in entries]
    if (
        len(ranked) > BAND or len(set(ranked)) != len(ranked)
        or len(previous) > SEATS or len(set(previous)) != len(previous)
        or any(flag is not None and (type(flag) is not int or flag not in (0, 1))
               for _, flag in entries)
    ):
        raise ValueError("invalid rank or retention memory")
    kept = set(previous)
    selected = sorted(ranked, key=lambda s: s not in kept)[:SEATS]
    return tuple(sorted(selected))


def allocate(entries, selected):
    """Weights use the account's own equity. Empty dictionaries are explicit exits."""
    flags = dict(entries)
    if (
        len(flags) != len(entries) or len(selected) > SEATS or len(set(selected)) != len(selected)
        or not set(selected) <= flags.keys()
    ):
        raise ValueError("unexpected candidate")
    unit = D(1) / SEATS
    positive = [s for s in selected if flags[s] == 1]
    spread = {}
    if positive:
        # Preserve the exact aggregate budget even for a short band with an odd divisor.
        total = unit * len(positive)
        equal = total / len(selected)
        spread = dict.fromkeys(selected[:-1], equal)
        spread[selected[-1]] = total - sum(spread.values(), D())
    return dict(
        half=dict.fromkeys(selected, unit/2), full=dict.fromkeys(selected, unit),
        trend=dict.fromkeys(positive, unit), spread=spread,
    )


def schedules(tape, interval):
    if interval not in INTERVALS or not tape:
        raise ValueError("unsupported clock or empty tape")
    memory, result = {}, {}
    last = None
    for index, (day, entries) in enumerate(tape):
        if not isinstance(day, date) or (last is not None and day <= last):
            raise ValueError("invalid trading clock")
        last = day
        offset = index % interval
        names = select(entries, memory.get(offset, ()))
        memory[offset] = names
        result[day] = allocate(entries, names)
    return result


def run(*, observe=None):
    filename, expected, _ = scope.TARGETS[0]
    source = risk.read_archive((Path("data/backtests") / filename).read_bytes(), expected)
    store = replay.WarmLayerStore()
    files = replay.verified_files(store, ref.RELEASE)
    if (
        source["market_sha256"] != replay.digest(files) or source["release"] != ref.RELEASE
        or source["factor_version"] != ref.VERSION or (ref.TRAIN, carry.HOLD) != (120, 20)
    ):
        raise ValueError("unverified history or factor definitions")
    verified = carry.verify_status()
    elapsed, reports = [], {}
    for label in study.PERIODS:
        with duckdb.connect(config={
            "threads": 2, "memory_limit": "3GB", "max_temp_directory_size": "0B",
        }) as con:
            days, reports[label] = segment(
                con, store, label, source["periods"][label], elapsed, observe=observe,
            )
            elapsed.extend(days)
    if (
        verified != elapsed or carry.verify_status() != elapsed
        or files != replay.verified_files(store, ref.RELEASE)
    ):
        raise ValueError("status, calendar or release changed")
    return dict(
        plan=PLAN, version=VERSION, scope=scope.VERSION, catalog_sha256=CATALOG,
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, factor_version=ref.VERSION, release=ref.RELEASE,
        market_sha256=replay.digest(files), status_sha256=carry.STATUS, decisions_sha256=expected,
        calendar_sha256=replay.digest(elapsed), sessions=len(elapsed), periods=reports,
    )


if __name__ == "__main__":
    print(json.dumps(run(), default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
