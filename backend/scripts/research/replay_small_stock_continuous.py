"""Continuous cash, positions, orders and drawdown on frozen, segmented research signals."""

import argparse
import json
from collections import Counter
from copy import copy, deepcopy
from dataclasses import dataclass, field, replace
from decimal import Decimal as D
from pathlib import Path
from statistics import mean

import duckdb

from app.backtest import TargetWeightSignal
from app.backtest.engine import BacktestResult
from app.backtest.stock_scenario import (
    StockExecutionStress,
    StockReplayScenario,
    UnsettledStockAction,
)
from scripts.research import (
    challenge_small_stock_drawdown as risk,
    compare_stock_rejection_factors as study,
    compare_stock_risk_filters as ref,
    replay_dynamic_stock_pool as replay,
    small_stock_account as small,
    small_stock_close_orders as locked,
)

SCHEDULE = "8fe39bd38f223b9f6ceff6d9581619935cf8912032cb02858f00912355751470"
DECISIONS = "027941da40510bd893f7d544e63f77072d52885852f7455a0569efa8ae50239d"
HOLD = 20
PRIMARY = ("original20", "fixed30", "fixed50", "fixed100", "adaptive", "guard50")
STATUS = "644ccfc42948e632880812e868aad1d28b594b1207aac58adbe435dae6c1e7b0"
MODES = (*risk.SCENARIOS, "decline_floor")
BASE = "fixed50"
PARENT = {"adaptive": "fixed100", "guard50": BASE}


def status_digest(con, days):
    """Fingerprint dated decisions and suspension evidence, including absent and duplicate keys."""
    if not days or days != sorted(set(days)):
        raise ValueError("ordered exchange sessions required")
    rows = []
    for i in range(0, len(days), 100):
        block = days[i:i+100]
        rows.extend(con.execute("""
            WITH records AS (
                SELECT trade_date,
                       to_json([symbol, status, source_name, batch_id::VARCHAR])::VARCHAR AS line
                FROM control.market.security_status_event WHERE trade_date BETWEEN ? AND ?
            )
            SELECT trade_date, count(*), sha256(string_agg(line, chr(10) ORDER BY line))
            FROM records GROUP BY trade_date ORDER BY trade_date
        """, [block[0], block[-1]]).fetchall())
    if [r[0] for r in rows] != days:
        raise ValueError("missing or off-calendar trading status evidence")
    return replay.digest(rows)


def verify_status():
    with duckdb.connect(config={
        "threads": 2, "memory_limit": "1GB", "max_temp_directory_size": "0B",
    }) as con:
        con.execute("ATTACH 'data/stock_master.duckdb' AS control (READ_ONLY)")
        days = [r[0] for r in con.execute("""
            SELECT trade_date FROM control.market.trading_calendar WHERE exchange='SH' AND is_open
            AND trade_date BETWEEN ? AND ? ORDER BY trade_date
        """, [ref.PERIODS[study.PERIODS[0]].start, ref.PERIODS[study.PERIODS[-1]].end]).fetchall()]
        if len(days) != 2210 or status_digest(con, days) != STATUS:
            raise ValueError("unverified historical suspension or trading status")
        return days


def tail_inputs(inputs, symbol, dates):
    return [
        (d, inputs.quotes.get((symbol, d)), symbol in inputs.events.get(d, {})) for d in dates
    ]


def remember_tails(inputs, quantities, days, tails):
    """Last two non-suspended sessions, including any holes or ex dates."""
    remaining = {}
    for s, q in quantities.items():
        if not q:
            continue
        dates = [d for d in inputs.calendar[s] if days[0] <= d <= days[-1]]
        remaining[s] = (tails.get(s, []) + tail_inputs(inputs, s, dates[-2:]))[-2:]
    return remaining


def with_tails(inputs, days, tails):
    """Restore only stale valuation marks. Never supply quotes, bands or trading permission."""
    extra = {}
    for s, previous in tails.items():
        dates = [d for d in inputs.calendar[s] if days[0] <= d <= days[-1]][:2]
        if not dates:
            continue
        rows = previous + tail_inputs(inputs, s, dates)
        grid = [d for d, _, _ in rows]
        if grid != sorted(set(grid)) or len(previous) > 2:
            raise ValueError("misaligned carry history")
        quotes = {(s, d): bar for d, bar, _ in rows if bar is not None}
        ex_dates = {(s, d) for d, _, action in rows if action}
        marks = replay.frozen_marks(quotes, {s: grid}, ex_dates)
        for d in dates:
            key = s, d
            if key in inputs.marks:
                if key not in marks or marks[key].close != inputs.marks[key].close:
                    raise ValueError("inconsistent carry mark")
            elif key in marks:
                extra[key] = marks[key]
    return replace(inputs, marks={**inputs.marks, **extra}) if extra else inputs


def local_grid(days, elapsed, offset):
    if not 0 <= offset < HOLD or elapsed < 0 or days != sorted(set(days)):
        raise ValueError("invalid continuous trading clock")
    return days[(offset-elapsed) % HOLD::HOLD]


def restore(days, archived, anchors):
    """Prove all 20 local grids against the earlier hashes before changing the clock."""
    if (
        [d for d, _ in archived] != [str(d) for d in days]
        or [p["offset"] for p in anchors] != list(range(HOLD+1))
    ):
        raise ValueError("missing frozen dates or offsets")
    plans = {k: {} for k in ("original20", "retain8", *risk.WEIGHTS)}
    for d, (_, pair) in zip(days, archived, strict=True):
        for k in ("original20", "retain8"):
            names, value = pair[k]
            if (
                names != sorted(set(names)) or (not names) != (value is None)
                or (k == "retain8" and (len(names) != 8 or not all(map(small.main_board, names))))
            ):
                raise ValueError("invalid frozen names")
            w = D(value) if names else D()
            if not w.is_finite() or (names and w <= 0) or w*len(names) > 1:
                raise ValueError("invalid frozen weight")
            plans[k][d] = dict.fromkeys(names, w)
        for name, scale in risk.WEIGHTS.items():
            plans[name][d] = dict.fromkeys(plans["retain8"][d], scale/8)
    for p in anchors[:HOLD]:
        grid = days[p["offset"]::HOLD]
        if p["weights_sha256"] != {
            k: replay.digest([(d, schedule[d]) for d in grid]) for k, schedule in plans.items()
        }:
            raise ValueError("changed frozen weights")
    return plans


def needed(plans, grid, states):
    names = {s for d in grid for s in plans[d]}
    for state in states:
        if state.failure:
            continue
        book = state.book
        names.update(s for s, count in book.positions.items() if count)
        names.update(book.retry_sells)
        names.update(book.deferred_buys)
        names.update(book.pending)
    # Selection is already frozen. These zero-weight placeholders only bound the quote query.
    return [TargetWeightSignal(grid[0], s, D()) for s in sorted(names)]


def audit_segment(con, inputs, book, previous, first_trade):
    start = book.daily[previous-1].total_equity if previous else small.CASH
    end = book.daily[-1].total_equity
    part = BacktestResult(
        start, end, end/start-1, book.trades[first_trade:], book.holdings, book.daily[previous:],
    )
    replay.verify_execution(con, part, inputs.marks, inputs.events, inputs.suspended_days)
    result = book.policy.report(inputs.quotes, None, part)["fill_band_origins"]
    if sum(result.values()) != len(part.trades):
        raise ValueError("missing price-band evidence")
    return result


@dataclass
class Account:
    mode: str
    book: locked.Book = field(init=False)
    origins: Counter = field(default_factory=Counter)
    actions: list = field(default_factory=list)
    boundaries: list = field(default_factory=list)
    failure: dict | None = None
    name_days: int = 0
    peak_names: int = 0
    tails: dict = field(default_factory=dict)

    def __post_init__(self):
        if self.mode not in MODES:
            raise ValueError("unknown execution scenario")
        costs = small.Costs("base" if self.mode == "decline_floor" else self.mode)
        self.book = locked.Book(costs, None)

    def apply(self, con, market, days, weights, guard, prefix=None):
        if self.failure:
            return
        inputs, inferred = market
        b = self.book
        pos, count = len(b.daily), len(b.trades)
        if (
            not days or days != sorted(set(days)) or not weights.keys() <= set(days)
            or b.holdings or (pos and b.daily[-1].trade_date >= days[0])
        ):
            raise ValueError("invalid segment boundary")
        inputs = with_tails(inputs, days, self.tails)
        b.policy = copy(inputs.audit if self.mode == "stored" else inferred)
        b.policy.evidence = deepcopy(b.policy.evidence)
        b.policy.slippage = b.costs.bps/10000
        if not isinstance(b.policy, small.StatusAudit) or b.policy.provisional_keys:
            raise ValueError("dated price bands required")
        estimate = self.mode == "decline_floor"
        events = StockReplayScenario(
            inputs.events, inputs.industries, b.costs.dividend_tax, use_plan_quantities=True,
            stress=StockExecutionStress(
                star_minimum=True, fractional="floor" if estimate else "block",
                decline_rights=estimate,
            ),
        )
        check = None
        try:
            b.advance(days, inputs, events, weights, guard)
            self.origins.update(audit_segment(con, inputs, b, pos, count))
            if prefix is not None:
                check = risk.reduced(b.finish(con, inputs, days)[0])
            self.name_days += len(b.holdings)
            self.tails = remember_tails(inputs, b.positions, days, self.tails)
            n = Counter(p.trade_date for p in b.holdings)
            self.peak_names = max(self.peak_names, max(n.values(), default=0))
            self.boundaries.append(dict(
                day=days[-1], equity=b.daily[-1].total_equity, peak=b.peak, cash=b.cash,
                held=sum(1 for q in b.positions.values() if q),
                pending=len(b.pending), deferred=len(b.deferred_buys), retries=len(b.retry_sells),
                trades=len(b.trades)-count,
            ))
        except (UnsettledStockAction, replay.UnresolvedStockMark) as exc:
            check = self.failure = dict(blocked=str(exc), trades_before_block=len(b.trades))
        finally:
            self.actions.extend(events.stress.adjustments)
            b.policy = None
            b.holdings.clear()  # Already checked. The live quantities, marks and orders persist.
        if prefix is not None and json.loads(json.dumps(check, default=str)) != prefix:
            raise ValueError("first-period execution drift")

    def summary(self, days, grid, ends):
        b = self.book
        provenance = dict(boundaries=self.boundaries, adjustments=self.actions)
        if self.failure:
            return {**self.failure, **provenance}
        if [d for d, *_ in b.budgets] != grid or len(self.boundaries) != len(study.PERIODS):
            raise ValueError("lost or duplicated a rebalance")
        try:
            b.validate_orders(days)
        except UnsettledStockAction as exc:
            return dict(blocked=str(exc), trades_before_block=len(b.trades), **provenance)
        if not b.trades and any(w for _, w, _, _ in b.budgets):
            return dict(blocked="no fills", **provenance)
        levels = [p.total_equity for p in b.daily]
        costs = small.cost_summary(b.trades, b.costs)
        return dict(
            **provenance, **small.drawdown_path(b.daily, small.CASH),
            total=levels[-1]/small.CASH-1, final=levels[-1],
            exposure=mean(p.market_value/p.total_equity for p in b.daily),
            flat_days=sum(not p.market_value for p in b.daily), peak_names=self.peak_names,
            average_names=D(self.name_days)/len(days), terminal_value=b.daily[-1].market_value,
            trades=len(b.trades), orders=len(b.orders), origins=self.origins, reasons=b.counts,
            costs=costs, turnover=costs["notional"]/mean(levels), decisions=len(b.budgets),
            mean_budget=mean(w*scale for _, w, scale, _ in b.budgets),
            zero_budget=sum(not w for _, w, _, _ in b.budgets),
            orders_sha256=replay.digest(b.orders), decisions_sha256=replay.digest(b.budgets),
            trades_sha256=replay.digest(b.trades), equity_sha256=replay.digest(levels),
            month_ends=[levels[i] for i in ends],
        )


def month_ends(days):
    return [
        i for i, d in enumerate(days)
        if i == len(days)-1 or (d.year, d.month) != (days[i+1].year, days[i+1].month)
    ]


def snapshot(states, names, days, offset, ends):
    grid = days[offset::HOLD]
    accounts, paired = {}, {}
    for mode in MODES:
        rows = accounts[mode] = {}
        results = {}
        for name in names:
            state = states[offset, mode, name]
            rows[name] = state.summary(days, grid, ends)
            results[name] = None if "blocked" in rows[name] else BacktestResult(
                small.CASH, rows[name]["final"], rows[name]["total"], [], [], state.book.daily,
            )
        paired[mode] = {
            k: risk.compare_daily(results[BASE], r) for k, r in results.items() if k != BASE
        }
        if mode == "decline_floor":
            for name, row in rows.items():
                if not row["adjustments"] and row != accounts["base"][name]:
                    raise ValueError("settlement sensitivity changed an unaffected account")
        if "original20" in results:
            paired[mode]["from_original"] = risk.compare_daily(results["original20"], results[BASE])
    return dict(
        offset=offset, first=grid[0], decisions=len(grid), accounts=accounts, vs_half=paired,
    )


def requested(plans, grid, names):
    """Load a common quote set, never assuming the experimental targets equal the control."""
    return {d: {s for name in names for s in plans[PARENT.get(name, name)][d]} for d in grid}


def group(con, states, offset, names, days, grid, plans, prior, anchors):
    current = [states[offset, mode, name] for mode in MODES for name in names]
    if not current or all(row.failure for row in current):
        return
    symbols = needed(requested(plans, grid, names), grid, current)
    # Only the immediately preceding exchange day is needed for adjacent price bands.
    market = small.inputs_for(con, symbols, prior[-1:]+days)
    for name in names:
        weights = {d: plans[PARENT.get(name, name)][d] for d in grid}
        for mode in MODES:
            prefix = None
            if not prior and name in anchors[offset]["accounts"] and mode in risk.SCENARIOS:
                prefix = anchors[offset]["accounts"][name][mode]
            states[offset, mode, name].apply(
                con, market, days, weights, name in PARENT, prefix,
            )


def segment(con, store, label, decisions, archive, prior, states, names, extra, baskets):
    period = ref.PERIODS[label]
    replay.prepare_market(con, store, ref.RELEASE, period.history, period.end)
    control = replay.control_digest(con, period.history, period.end)
    if control != archive["control_sha256"] or control != decisions["control_sha256"]:
        raise ValueError("historical inputs changed")
    available = ref.period_days(con, period)
    days = available[ref.TRAIN:]
    if prior and prior[-ref.TRAIN:] != available[:ref.TRAIN]:
        raise ValueError("nonadjacent trading periods")
    anchors = archive["phases"]
    plans = restore(days, decisions["decisions"], anchors)
    for key, budgets in extra.items():
        selected = baskets.get(key, plans["retain8"])
        plans[key] = {d: dict.fromkeys(selected[d], budgets[d]/8) for d in days}
    ref.build_history(con, break_ambiguous_actions=True)
    for offset in range(HOLD):
        grid = local_grid(days, len(prior), offset)
        for original in (True, False):
            subset = [name for name in names if (name == "original20") == original]
            group(con, states, offset, subset, days, grid, plans, prior, anchors)
    if control != replay.control_digest(con, period.history, period.end):
        raise ValueError("control changed during replay")
    return days


def run(
    signal_bytes, schedule_bytes, *, names=PRIMARY, extra=None, ticket_audit=None, variants=None,
    baskets=None,
):
    frozen = risk.read_archive(signal_bytes, DECISIONS)
    study_data = risk.read_archive(schedule_bytes, SCHEDULE)
    extra = {} if extra is None else extra
    variants = {} if variants is None else variants
    baskets = {} if baskets is None else baskets
    store = replay.WarmLayerStore()
    files = replay.verified_files(store, ref.RELEASE)
    if (
        len(names) > len(PRIMARY)
        or not set(variants) <= set(extra)
        or not set(baskets) <= set(extra)
        or set(extra) & set(PRIMARY) or not set(names) <= (set(PRIMARY) | set(extra))
        or len(set(names)) != len(names) or BASE not in names or not set(extra) <= set(names)
        or set(extra) & {"retain8"}
        or (risk.phases.HOLD, locked.LOSS_SCALE) != (HOLD, D("0.10"))
    ):
        raise ValueError("changed comparison or trading clock")
    for source in (frozen, study_data):
        if (
            source["release"] != ref.RELEASE or source["market_sha256"] != replay.digest(files)
            or source["phase_sha256"] != risk.CALENDAR or source["order_sha256"] != risk.ORDERS
            or source["factor_version"] != ref.VERSION or source["fee_model"] != small.Costs.version
            or (
                D(source["initial_cash"]), D(source["commission_rate"]),
                D(source["minimum_commission"]),
            ) != (small.CASH, small.RATE, small.MINIMUM)
            or {k: D(v) for k, v in source["constraints"].items()} != small.SETTINGS
        ):
            raise ValueError("unverified market or changed account settings")
    verified_days = verify_status()
    for selected in baskets.values():
        if list(selected) != verified_days or any(
            len(row) != 8 or len(set(row)) != 8 or not all(map(small.main_board, row))
            for row in selected.values()
        ):
            raise ValueError("invalid eight-name main-board schedule")
    days = []
    states = {
        (i, mode, n): variants.get(n, Account)(mode)
        for i in range(HOLD) for mode in MODES for n in names
    }
    for label in study.PERIODS:
        with duckdb.connect(config={
            "threads": 2, "memory_limit": "3GB", "max_temp_directory_size": "0B",
        }) as con:
            days.extend(segment(
                con, store, label, frozen["periods"][label], study_data["periods"][label],
                days, states, names, extra, baskets,
            ))
    if (
        days != verified_days or days != verify_status()
        or any(list(x) != days for x in extra.values())
    ):
        raise ValueError("incomplete trading calendar")
    if files != replay.verified_files(store, ref.RELEASE):
        raise ValueError("changed market during replay")
    ends = month_ends(days)
    reports = [snapshot(states, names, days, i, ends) for i in range(HOLD)]
    if ticket_audit is not None:
        for row in reports:
            i = row["offset"]
            row["tickets"] = {
                name: ticket_audit(tuple(
                    t.fill_price*t.quantity for t in states[i, "base", name].book.trades
                ))
                for name in names if "total" in row["accounts"]["base"][name]
            }
    return dict(
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, segmented_selection=True, initial_cash=small.CASH,
        commission_rate=small.RATE, minimum_commission=small.MINIMUM, constraints=small.SETTINGS,
        fee_model=small.Costs.version, market_sha256=replay.digest(files), release=ref.RELEASE,
        factor_version=ref.VERSION, schedule_sha256=SCHEDULE, decisions_sha256=DECISIONS,
        sessions=len(days), calendar_sha256=replay.digest(days), months=[days[i] for i in ends],
        status_sha256=STATUS,
        phases=reports,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--decisions", type=Path, required=True)
    parser.add_argument("--study", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(
        run(args.decisions.read_bytes(), args.study.read_bytes()),
        default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ))
