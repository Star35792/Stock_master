"""Measure main-board performance against ex-post exposure controls, never used by orders."""

import json
from decimal import Decimal as D
from math import prod
from pathlib import Path
from statistics import mean

import duckdb

from scripts.research import (
    challenge_small_stock_market_budget as reference,
    match_main_board_starts as paired,
    replay_dynamic_stock_pool as replay,
    replay_main_board as original,
    replay_small_stock_continuous as carry,
    small_stock_account as small,
    stock_suspension_ledger as suspended,
)

ARTIFACT = "20261228-0927-main-board-matched.json"
SHA256 = "0925e263cf971bb3d846c302c60f8b053f00cd9dc790809c4266af6c99bc26cc"
VERSION = "main-board-lagged-index-v1"
MODES = ("base", "stress", "defer_floor", "defer_stress")
LENGTH = 240


def levels(points, days):
    """Daily net asset value and exposure as of the *preceding* close."""
    if (
        not days or days != sorted(set(days))
        or [p.trade_date for p in points] != days
        or any(
            not all(isinstance(x, D) and x.is_finite() and x >= 0 for x in (
                p.cash, p.market_value, p.total_equity,
            )) or p.total_equity <= 0 or p.total_equity != p.cash + p.market_value
            for p in points
        )
        or points[0].cash != small.CASH or points[0].market_value
    ):
        raise ValueError("invalid account clock or daily balances")
    return (
        [p.total_equity for p in points],
        [D(), *(p.market_value / p.total_equity for p in points[:-1])],
    )


def compound(returns, weights):
    if not returns or returns[0] != 0:
        raise ValueError("first session must be the initial comparison close")
    curve, value = [], small.CASH
    for ret, weight in zip(returns, weights, strict=True):
        if not (
            isinstance(ret, D) and ret.is_finite() and ret > -1
            and isinstance(weight, D) and weight.is_finite() and 0 <= weight <= 1
        ):
            raise ValueError("invalid reference return or weight")
        value *= 1 + weight*ret
        curve.append(value)
    return curve


def describe(values, initial=small.CASH):
    high, drawdown = initial, D()
    for value in values:
        if value <= 0:
            raise ValueError("nonpositive balance")
        high = max(high, value)
        drawdown = min(drawdown, value/high-1)
    return dict(total=values[-1]/initial-1, drawdown=drawdown)


def splits(days, length=LENGTH):
    """Keep a short initial period separate. Each subsequent slice uses its prior close."""
    if length < 1 or not days or days != sorted(set(days)):
        raise ValueError("invalid block calendar")
    return [
        (max(0, end-length), end) for end in reversed(range(len(days), 0, -length))
    ]


def sections(values, spans):
    return [
        describe(values[left:right], values[left-1] if left else small.CASH)
        for left, right in spans
    ]


def discard_best(values, index, ends):
    """Drop the same three account-selected calendar months from both series as a stress."""
    if len(values) != len(index) or not ends or ends[-1] != len(values)-1:
        raise ValueError("invalid calendar stress")
    ratios = []
    for series in (values, index):
        subset = [small.CASH, *(series[i] for i in ends)]
        ratios.append([b/a for a, b in zip(subset[:-1], subset[1:], strict=True)])
    selected = sorted(range(len(ends)), key=lambda i: (-ratios[0][i], i))[:3]
    if len(selected) >= len(ends):
        raise ValueError("not enough months")
    return dict(
        removed=selected, strategy=prod(q for i, q in enumerate(ratios[0]) if i not in selected)-1,
        lagged=prod(q for i, q in enumerate(ratios[1]) if i not in selected)-1,
    )


def diagnostic(points, row, days, returns, spans, ends):
    if "blocked" in row:
        return dict(blocked=True)
    net, lag = levels(points, days)
    if (
        row["equity_sha256"] != replay.digest(net)
        or any(D(row[k]) != v for k, v in describe(net).items())
        or [D(x) for x in row["month_ends"]] != [net[i] for i in ends]
    ):
        raise ValueError("changed strategy path")
    shadow = compound(returns, lag)
    # A hindsight daily constant allocation with identical mean across return intervals.
    average = mean(lag[1:])
    fixed = compound(returns, [average]*len(days))
    return dict(
        mean_lag=average, lagged=describe(shadow), fixed=describe(fixed),
        path_sha256=replay.digest((lag, shadow, fixed)),
        without_best=discard_best(net, shadow, ends),
        strategy_blocks=sections(net, spans), lagged_blocks=sections(shadow, spans),
    )


def observed(label, days, states, past, matched):
    """Reconcile the entire account record, including accounts that could not complete."""
    old = past["periods"][label]
    recent = matched["periods"][label]
    if old["calendar_sha256"] != replay.digest(days) or (
        recent["calendar_sha256"] != old["calendar_sha256"]
    ):
        raise ValueError("unaligned verified dates")
    previous = paired.index(recent, earlier=paired.index(old))
    ends = carry.month_ends(days)
    rows = {}
    for key, state in states.items():
        clock, offset, name, mode = key
        row = state.outcome(days, days[offset::clock], ends)
        if row != previous[key]:
            raise ValueError(f"changed earlier settlement {key}")
        rows[key] = row
    return rows


def activity(book, days, offset, row):
    """Attribute empty closes to the most recent target eligible for a next-day order."""
    budgets = {d: w for d, w, _, _ in book.budgets}
    if (
        list(budgets) != days[offset::60] or len(budgets) != len(book.budgets)
        or any(not D() <= w <= 1 for w in budgets.values())
        or [p.trade_date for p in book.daily] != days
    ):
        raise ValueError("unverified investment clock")
    idle = zero_flat = requested_flat = exit_held = 0
    current = None
    active = []
    for day, p in zip(days, book.daily, strict=True):
        if current is None:
            idle += 1
            if p.market_value:
                raise ValueError("held before the first possible fill")
        else:
            active.append(p.market_value/p.total_equity)
            if not p.market_value:
                if current:
                    requested_flat += 1
                else:
                    zero_flat += 1
            elif not current:
                exit_held += 1
        # A close decision can affect holdings no earlier than the next trading session.
        current = budgets.get(day, current)
    if idle != offset+1 or idle+zero_flat+requested_flat != row["flat_days"] or not active:
        raise ValueError("unattributed idle days")
    return dict(
        initial=idle, zero_flat=zero_flat, requested_flat=requested_flat, exit_held=exit_held,
        active_exposure=mean(active),
    )


def examine(days, states, rows, total_index):
    indices = [total_index[d] for d in days]
    returns = [D(), *(b/a-1 for a, b in zip(indices[:-1], indices[1:], strict=True))]
    reference_curve = [small.CASH*v/indices[0] for v in indices]
    spans, ends = splits(days), carry.month_ends(days)
    records = []
    for key, state in states.items():
        _, i, name, mode = key
        info = diagnostic(state.book.daily, rows[key], days, returns, spans, ends)
        if "blocked" not in info:
            info["activity"] = activity(state.book, days, i, rows[key])
        records.append(dict(offset=i, name=name, mode=mode, row=info))
    return dict(
        calendar_sha256=replay.digest(days), sessions=len(days),
        blocks=[(days[i], days[j-1], j-i) for i, j in spans], months=[days[i] for i in ends],
        full=describe(reference_curve), full_blocks=sections(reference_curve, spans),
        accounts=records,
    )


def current():
    anchor = paired.risk.read_archive((Path("data/backtests") / ARTIFACT).read_bytes(), SHA256)
    past, frozen, days, store, files, tape = paired.source()
    if (
        anchor["previous_sha256"] != paired.ANCHOR or anchor["version"] != paired.VERSION
        or anchor["status_sha256"] != carry.STATUS or anchor["ranks_sha256"] != original.SHA256
        or anchor["market_sha256"] != replay.digest(files)
        or anchor["catalog_sha256"] != paired.ranks.CATALOG
        or not anchor["research_only"] or anchor["pit_verified"]
        or anchor["survivorship_bias_resolved"] or anchor["tradability_verified"]
    ):
        raise ValueError("unverified replay inputs")
    return anchor, past, frozen, days, store, files, tape


def replay_windows(make_states, advance):
    """Run isolated accounts against the same integrity-checked segments and a fresh last year."""
    anchor, past, frozen, days, store, files, tape = current()
    count, states, recent = 0, {}, None
    for label in paired.study.PERIODS:
        with duckdb.connect(config={
            "threads": 2, "memory_limit": "3GB", "max_temp_directory_size": "0B",
        }) as con, original.market_segment(
            con, store, label, frozen["periods"][label], tape, count, states, days,
        ) as (catalog, market, block):
            if not states:
                states.update(make_states(catalog))
            facts = suspended.sources(con, market[0], block)
            if facts.sha256 != anchor["suspensions"][label]:
                raise ValueError("changed settlement source")
            advance(con, market, facts, states, tape, block, count)
            if label == "recent":
                if days[count:] != block or len(block) != LENGTH:
                    raise ValueError("unexpected recent dates")
                recent = make_states(catalog)
                advance(con, market, facts, recent, tape[count:], block, 0)
            if facts.sha256 != suspended.sources(con, market[0], block).sha256:
                raise ValueError("changed settlement during replay")
            count += len(block)
    if (
        count != len(days) or not recent or days != carry.verify_status()
        or files != replay.verified_files(store, paired.ref.RELEASE)
    ):
        raise ValueError("incomplete or inconsistent replay")
    return anchor, past, days, dict(continuous=(days, states), recent=(days[-LENGTH:], recent))


def accounts(catalog):
    return {
        (60, i, rule, mode): paired.Account(mode, catalog)
        for i in range(60) for rule in paired.ARMS for mode in MODES
    }


def advance_accounts(con, market, facts, states, tape, days, prior):
    # Retention is computed only from each phase's earlier observations.
    plans = paired.ranks.schedules(tape[:prior+len(days)], 60)
    paired.advance(con, market, facts, states, {(60, 0): plans}, days, prior)


def benchmark(days):
    _, totals = reference.controls(after_replay=True)
    if list(totals) != days or reference.index.digest(totals) != reference.index.LEVEL_HASH:
        raise ValueError("different gross total return clock")
    return totals


def run():
    anchor, past, days, windows = replay_windows(accounts, advance_accounts)
    verified = {
        label: observed(label, calendar, states, past, anchor)
        for label, (calendar, states) in windows.items()
    }
    totals = benchmark(days)
    return dict(
        version=VERSION, research_only=True, ex_post=True, pit_verified=False,
        tradability_verified=False, survivorship_bias_resolved=False, matched_sha256=SHA256,
        benchmark_sha256=reference.index.LEVEL_HASH, provenance_sha256=reference.index.HISTORY_HASH,
        periods={
            label: examine(calendar, states, verified[label], totals)
            for label, (calendar, states) in windows.items()
        },
    )


if __name__ == "__main__":
    print(json.dumps(run(), default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
