"""Replay a frozen main-board rank tape on independent long and recent cash accounts."""

import json
from contextlib import contextmanager
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import duckdb

from app.backtest import TargetWeightSignal
from scripts.research import (
    challenge_small_stock_drawdown as risk,
    compare_stock_rejection_factors as study,
    compare_stock_risk_filters as ref,
    freeze_main_board as ranks,
    main_board_account as account,
    main_board_eligibility as scope,
    replay_dynamic_stock_pool as replay,
    replay_small_stock_continuous as carry,
    small_stock_account as small,
)

ARCHIVE = "20261228-0902-main-board-ranks.json"
SHA256 = "a92c1b3f995af2143b4d40397bf921df77d84e156e92bb5b84a4063593ca20c5"
VERSION = "main-board-cash-clocks-v1"


def restore(source, days, files):
    expected = dict(
        plan=ranks.PLAN, version=ranks.VERSION, scope=scope.VERSION, catalog_sha256=ranks.CATALOG,
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, factor_version=ref.VERSION, release=ref.RELEASE,
        market_sha256=replay.digest(files), status_sha256=carry.STATUS,
        decisions_sha256=carry.DECISIONS, calendar_sha256=replay.digest(days), sessions=len(days),
    )
    if any(source.get(k) != v for k, v in expected.items()):
        raise ValueError("unverified main-board rank source")
    tape = []
    for label in study.PERIODS:
        period = ref.PERIODS[label]
        block = source["periods"][label]
        rows = block["tape"]
        if (
            replay.digest(rows) != block["tape_sha256"] or len(rows) != period.sessions
            or rows[0][0] != str(period.start) or rows[-1][0] != str(period.end)
        ):
            raise ValueError("changed rank tape or block")
        tape.extend((date.fromisoformat(d), entries) for d, entries in rows)
    if [d for d, _ in tape] != days:
        raise ValueError("misaligned rank tape")
    return tape


def prepare(tape):
    result = {}
    for interval in ranks.INTERVALS:
        plans = ranks.schedules(tape, interval)
        for arms in plans.values():
            account.verify_spread(arms["spread"], arms["trend"])
        result[interval] = plans
    if any(result[20][d] != result[60][d] for d, _ in tape[:20]):
        raise ValueError("cadence alternatives start with different instructions")
    return result


def new_accounts(universe):
    return {
        (interval, offset, name, mode): account.Account(mode, universe)
        for interval in ranks.INTERVALS for offset in range(interval)
        for name in ranks.ARMS for mode in account.MODES
    }


def advance(con, market, states, plans, all_days, days, prior):
    if all_days[prior:prior+len(days)] != days:
        raise ValueError("misaligned trading clock")
    for (interval, offset, name, _), state in states.items():
        grid = days[(offset-prior) % interval::interval]
        weights = {d: plans[interval][d][name] for d in grid}
        state.apply(con, market, days, weights, False)


def first_batch(state, day):
    b = state.book
    return (
        [o for o in b.orders if o.decision == day],
        [t for t in b.trades if t.signal_date == day],
    )


def report(states, days, plans):
    ends = carry.month_ends(days)
    rows = []
    for (interval, offset, name, mode), state in states.items():
        grid = days[offset::interval]
        if offset < 20 and interval == 60:
            other = states[20, offset, name, mode]
            if first_batch(state, grid[0]) != first_batch(other, grid[0]):
                raise ValueError("different first orders or fills on matched starts")
        result = state.summary(days, grid, ends)
        if mode == "decline_floor" and not result["adjustments"]:
            strict = rows[-2]
            if (
                (strict["interval"], strict["offset"], strict["name"], strict["mode"])
                != (interval, offset, name, "base") or result != strict["row"]
            ):
                raise ValueError("unchanged settlement changed results")
            result = {"same_as": "base"}
        rows.append(dict(interval=interval, offset=offset, name=name, mode=mode, row=result))
    return dict(
        start=days[0], end=days[-1], sessions=len(days), months=[days[i] for i in ends],
        calendar_sha256=replay.digest(days),
        targets_sha256={
            k: replay.digest([(d, v) for d, v in plan.items()]) for k, plan in plans.items()
        },
        accounts=rows,
    )


@contextmanager
def market_segment(
    con, store, label, block, tape, elapsed, states, all_days, *, keep_momentum=False,
):
    period = ref.PERIODS[label]
    replay.prepare_market(con, store, ref.RELEASE, period.history, period.end)
    catalog = scope.catalog(con)
    control = replay.control_digest(con, period.history, period.end)
    if catalog.sha256 != ranks.CATALOG or control != block["control_sha256"]:
        raise ValueError("main-board reference data changed")
    calendar = ref.period_days(con, period)
    days = calendar[ref.TRAIN:]
    prior = all_days[:elapsed]
    if (
        days != all_days[elapsed:elapsed+len(days)]
        or (prior and prior[-ref.TRAIN:] != calendar[:ref.TRAIN])
    ):
        raise ValueError("non-contiguous main-board dates")
    scope.verify_days(con, days)
    ref.build_history(con, break_ambiguous_actions=True)
    # Read the union of all candidates and carry positions only once for each block.
    # No selection, execution status or pricing rule depends on other accounts.
    requested = {
        d: {s for s, flag in entries} for d, entries in tape[elapsed:elapsed+len(days)]
    }
    symbols = carry.needed(requested, days, states.values())
    if not symbols:
        # No exposure for an entire segment. Supply a calendar key, never a positive weight.
        symbols = [TargetWeightSignal(days[0], "600000.SH", D())]
    # Mid-cycle exit research also inspects the original same-day factor for held names.
    extra_column = ", momentum_60" if keep_momentum else ""
    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE panel AS
        SELECT symbol, trade_date{extra_column} FROM panel
        WHERE symbol IN (SELECT unnest(?)) AND trade_date BETWEEN ? AND ?
    """, [[s.symbol for s in symbols], days[0], days[-1]])
    market = small.inputs_for(con, symbols, prior[-1:]+days)
    if any(
        not catalog.can_add(s, d, market[0].audit.status.get((s, d)))
        for d, selected in requested.items() for s in selected
    ):
        raise ValueError("frozen main-board candidate failed execution-time identity or status")
    yield catalog, market, days
    if (
        scope.catalog(con).sha256 != catalog.sha256
        or replay.control_digest(con, period.history, period.end) != control
    ):
        raise ValueError("control changed during main-board replay")


def segment(con, store, label, block, tape, elapsed, plans, states, all_days):
    with market_segment(
        con, store, label, block, tape, elapsed, states, all_days,
    ) as (catalog, market, days):
        if not states:
            states.update(new_accounts(catalog))
        advance(con, market, states, plans, all_days, days, elapsed)
        recent = None
        if label == "recent":
            fresh = new_accounts(catalog)
            local = prepare(tape[elapsed:])
            advance(con, market, fresh, local, days, days, 0)
            recent = report(fresh, days, local)
    return len(days), recent


def run():
    source = risk.read_archive((Path("data/backtests") / ARCHIVE).read_bytes(), SHA256)
    store = replay.WarmLayerStore()
    files = replay.verified_files(store, ref.RELEASE)
    days = carry.verify_status()
    tape = restore(source, days, files)
    if (
        (small.CASH, small.RATE, small.MINIMUM, small.LOT) != (50000, D("0.00015"), 5, 100)
        or account.SETTINGS != dict(
            cash_reserve_rate=D(), max_symbol_weight=D("0.20"), max_industry_weight=D("0.40"),
        )
        or (ranks.SEATS, ranks.BAND, ranks.INTERVALS) != (8, 16, (20, 60))
    ):
        raise ValueError("changed account settings or signal clock")
    plans = prepare(tape)
    elapsed, states, recent = 0, {}, None
    for label in study.PERIODS:
        with duckdb.connect(config={
            "threads": 2, "memory_limit": "3GB", "max_temp_directory_size": "0B",
        }) as con:
            length, recent = segment(
                con, store, label, source["periods"][label], tape, elapsed, plans, states, days,
            )
            elapsed += length
    if (
        elapsed != len(days) or recent is None or recent["sessions"] != 240
        or carry.verify_status() != days or replay.verified_files(store, ref.RELEASE) != files
    ):
        raise ValueError("unverified recent period, status or market")
    return dict(
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, version=VERSION, ranks_sha256=SHA256,
        release=ref.RELEASE, market_sha256=replay.digest(files), factor_version=ref.VERSION,
        status_sha256=carry.STATUS, catalog_sha256=ranks.CATALOG, scope=scope.VERSION,
        initial_cash=small.CASH, commission_rate=small.RATE, minimum_commission=small.MINIMUM,
        lot=small.LOT, constraints=account.SETTINGS, fee_model=account.costs.OpeningCosts.version,
        periods=dict(continuous=report(states, days, plans), recent=recent),
    )


if __name__ == "__main__":
    print(json.dumps(run(), default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
