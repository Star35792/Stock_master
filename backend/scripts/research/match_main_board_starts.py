"""All sixty same-day starts and isolated settlement sensitivities for two stock rules."""

import json
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import duckdb

from app.backtest.stock_scenario import StockExecutionStress
from scripts.research import (
    challenge_small_stock_drawdown as risk,
    compare_stock_rejection_factors as study,
    compare_stock_risk_filters as ref,
    freeze_main_board as ranks,
    main_board_account as account,
    replay_dynamic_stock_pool as replay,
    replay_main_board as original,
    replay_small_stock_continuous as carry,
    stock_suspension_ledger as suspended,
)

PREVIOUS = "20261228-0911-main-board-cash.json"
ANCHOR = "10df22708f27d5d2bba7a4b30ec52e87fc8575fb9a279b51a62d0d3b2879860d"
ARMS = ("half", "trend")
MODES = (*account.MODES, "defer_floor", "defer_stress")
CONTROL = {"decline_floor": "base", "defer_floor": "decline_floor", "defer_stress": "stress"}
VERSION = "main-board-shared-starts-v1"


class Deferred(account.Book):
    """Change only settlement. Never let a future reopening enter a suspended mark."""

    def __init__(self, universe, charges):
        super().__init__(universe, charges)
        self.facts = None
        self.released = []
        self.sale_tax = {}

    def advance(self, sessions, inputs, settlement, weights, guard, on_plan=None):
        if self.facts is None:
            raise ValueError("missing suspension facts")
        cash, count, pos = self.cash, len(self.trades), len(self.daily)
        ledger = suspended.Ledger(
            settlement.events, settlement.industries, settlement.tax_rate, True,
            StockExecutionStress(star_minimum=True, decline_rights=True, fractional="floor"),
            inputs=inputs, facts=self.facts, days=sessions, defer=True,
        )
        try:
            super().advance(sessions, inputs, ledger, weights, guard, on_plan)
            # verify() requires a closed local ledger. No carry across a boundary is assumed.
            ledger.verify(SimpleNamespace(
                initial_cash=cash, trades=self.trades[count:], positions=self.holdings,
                equity_curve=self.daily[pos:],
            ), dividend_tax={d: self.sale_tax[d] for d in sessions if d in self.sale_tax})
        finally:
            settlement.stress.adjustments.extend(ledger.stress.adjustments)
            for row in ledger.completed:
                self.released.append({**row, "terms": asdict(row["terms"])})


class Account(account.Account):
    def __init__(self, mode, universe):
        mapped = {"defer_floor": "base", "defer_stress": "stress"}.get(mode, mode)
        super().__init__(mapped, universe)
        if mode != mapped:
            self.book = Deferred(universe, self.book.costs)
        self.references = []

    def step(self, con, market, days, weights, facts, *, observe=False):
        if self.failure:
            return
        b = self.book
        count = len(b.trades)
        if isinstance(b, Deferred):
            b.facts = facts
        self.apply(con, market, days, weights, False)
        if observe:
            # Export only keys of executed adjacent-close fills for a later, read-only audit.
            for t in b.trades[count:]:
                key = t.symbol, t.trade_date
                if key in market[1].adjacent_keys:
                    if (
                        market[1].status[key] != "normal"
                        or market[1].bands[key][0] != "inferred_pre_close"
                        or market[0].audit.bands[key][0] != "missing_reference"
                        or t.symbol in market[0].events.get(t.trade_date, {})
                    ):
                        raise ValueError("unverified inferred fill")
                    self.references.append(key)

    def outcome(self, days, grid, ends):
        row = self.summary(days, grid, ends)
        if isinstance(self.book, Deferred) and self.book.released:
            row["released"] = self.book.released
        return json.loads(json.dumps(row, default=str))


def strategies(tape):
    """Independent fast starts at delays 0, 20 and 40. Do not reuse a running portfolio."""
    plans = {(60, 0): ranks.schedules(tape, 60)}
    for delay in (0, 20, 40):
        plans[20, delay] = ranks.schedules(tape[delay:], 20)
        for day, _ in tape[delay:delay+20]:
            if plans[20, delay][day] != plans[60, 0][day]:
                raise ValueError("unmatched first allocation")
    return plans


def scheduled(plans, clock, first, arm, days, prior):
    if not 0 <= first < 60 or clock not in (20, 60) or prior < 0:
        raise ValueError("bad offset or clock")
    plan = plans[clock, first//clock*clock]
    skip = first - prior if prior <= first else (first-prior) % clock
    return {d: plan[d][arm] for d in days[skip::clock]}


def accounts(universe):
    return {
        (k, i, name, mode): Account(mode, universe)
        for k in (20, 60) for i in range(60) for name in ARMS for mode in MODES
    }


def advance(con, market, facts, states, plans, days, prior):
    for (k, i, name, mode), state in states.items():
        state.step(
            con, market, days, scheduled(plans, k, i, name, days, prior), facts,
            observe=k == 60 and mode == "base",
        )


def index(block, *, earlier=None):
    """Restore previously verified records and unchanged settlement cases in a single pass."""
    lookup = {}
    for row in block["accounts"]:
        k, i, n, m = (row[field] for field in ("interval", "offset", "name", "mode"))
        key = k, i, n, m
        if key in lookup:
            raise ValueError("duplicate result")
        value = row["row"]
        if "prior" in value:
            if (
                value != {"prior": True} or value["prior"] is not True
                or earlier is None or key not in earlier
            ):
                raise ValueError("invalid prior reference")
            value = earlier[key]
        if "same_as" in value:
            linked = CONTROL.get(m)
            if (
                not linked or value != {"same_as": linked}
                or (k, i, n, linked) not in lookup
            ):
                raise ValueError("unexpected scenario reference")
            value = lookup[k, i, n, linked]
        lookup[key] = value
    return lookup


def quantities(block, days, states):
    """Count every eligible fill, with repetitions across independent starting accounts."""
    restored = index(block)
    origin = {}
    for name in ARMS:
        counts = Counter()
        for i in range(60):
            key = 60, i, name, "base"
            old = restored[key]
            state = states[key]
            keys = state.references
            if (
                len(keys) != old["audit"].get("adjacent_fills", 0) or len(set(keys)) != len(keys)
                or any(d not in days for s, d in keys)
            ):
                raise ValueError("missing or duplicate observed fill")
            if "total" in old:
                counts.update(keys)
        origin[name] = [(s, d, n) for (s, d), n in sorted(counts.items())]
    return origin


def snapshot(days, states, prior):
    if prior["calendar_sha256"] != replay.digest(days):
        raise ValueError("inconsistent observation window")
    earlier = index(prior)
    keys = quantities(prior, set(days), states)
    ends = carry.month_ends(days)
    rows, checked = [], 0
    results = {}
    for (k, i, name, mode), state in states.items():
        key = k, i, name, mode
        grid = days[i::k]
        if k == 60:
            other = states[20, i, name, mode]
            if original.first_batch(state, grid[0]) != original.first_batch(other, grid[0]):
                raise ValueError("different first execution")
        row = state.outcome(days, grid, ends)
        results[key] = row
        saved = row
        if key in earlier:
            if row != earlier[key]:
                raise ValueError(f"changed verified account {key}")
            checked += 1
            saved = {"prior": True}
        elif mode in CONTROL:
            linked = CONTROL[mode]
            control = results[k, i, name, linked]
            if row == control:
                saved = {"same_as": linked}
            elif (
                not row["adjustments"] and not row.get("released")
                and "blocked" not in row
            ):
                raise ValueError("changed unaffected settlement")
        rows.append(dict(interval=k, offset=i, name=name, mode=mode, row=saved))
    block = dict(
        start=days[0], end=days[-1], calendar_sha256=replay.digest(days),
        sessions=len(days), checked=checked, accounts=rows,
        adjacent=keys, adjacent_sha256=replay.digest(keys),
    )
    if checked != 480 or len(rows) != 1200 or index(block, earlier=earlier) != results:
        raise ValueError("incomplete matched accounting")
    return block


def source():
    prior = risk.read_archive((Path("data/backtests") / PREVIOUS).read_bytes(), ANCHOR)
    raw = risk.read_archive(
        (Path("data/backtests") / original.ARCHIVE).read_bytes(), original.SHA256,
    )
    days = carry.verify_status()
    store = replay.WarmLayerStore()
    files = replay.verified_files(store, ref.RELEASE)
    tape = original.restore(raw, days, files)
    if (
        prior["ranks_sha256"] != original.SHA256 or prior["version"] != original.VERSION
        or prior["market_sha256"] != replay.digest(files)
        or prior["status_sha256"] != carry.STATUS or prior["catalog_sha256"] != ranks.CATALOG
    ):
        raise ValueError("unexpected replay anchor")
    return prior, raw, days, store, files, tape


def run():
    previous, frozen, days, store, files, tape = source()
    plans = strategies(tape)
    prior, states, recent, sources = 0, {}, None, {}
    for label in study.PERIODS:
        with duckdb.connect(config={
            "threads": 2, "memory_limit": "3GB", "max_temp_directory_size": "0B",
        }) as con, original.market_segment(
            con, store, label, frozen["periods"][label], tape, prior, states, days,
        ) as (catalog, market, block):
            if not states:
                states.update(accounts(catalog))
            if block != days[prior:prior+len(block)]:
                raise ValueError("changed segment dates")
            facts = suspended.sources(con, market[0], block)
            sources[label] = facts.sha256
            advance(con, market, facts, states, plans, block, prior)
            if label == "recent":
                fresh = accounts(catalog)
                advance(con, market, facts, fresh, strategies(tape[prior:]), block, 0)
                recent = snapshot(block, fresh, previous["periods"]["recent"])
            if sources[label] != suspended.sources(con, market[0], block).sha256:
                raise ValueError("suspension inputs changed")
            prior += len(block)
    if (
        prior != len(days) or not recent or days != carry.verify_status()
        or replay.verified_files(store, ref.RELEASE) != files
    ):
        raise ValueError("changed market or incomplete paired history")
    return dict(
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, version=VERSION, previous_sha256=ANCHOR,
        ranks_sha256=original.SHA256, release=ref.RELEASE, market_sha256=replay.digest(files),
        status_sha256=carry.STATUS, catalog_sha256=ranks.CATALOG, suspensions=sources,
        periods=dict(
            recent=recent, continuous=snapshot(days, states, previous["periods"]["continuous"]),
        ),
    )


if __name__ == "__main__":
    print(json.dumps(run(), default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
