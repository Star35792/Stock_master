"""Continuous and nine disjoint cash-start windows for the trailing distribution comparison."""

import json
from collections import Counter
from decimal import Decimal as D
from statistics import median

import duckdb

from scripts.research import (
    attribute_main_board_returns as attribution,
    main_board_income as income,
    main_board_variants as experiment,
    match_main_board_starts as paired,
    replay_dynamic_stock_pool as replay,
    replay_main_board as original,
    replay_small_stock_continuous as carry,
    stock_suspension_ledger as suspended,
)

PLAN = "f0ee413"
VERSION = "main-board-observed-income-v1"
LENGTH = 240


def membership(first, stop):
    """Local slice boundaries. Never reset the per-window phase at a market partition."""
    if not 0 <= first < stop <= 2210:
        raise ValueError("invalid source partition")
    return [
        (number, start, max(first, start), min(stop, start+LENGTH))
        for number, start in enumerate(range(50, 2210, LENGTH), start=1)
        if start < stop and start+LENGTH > first
    ]


def describe(rows):
    complete = [r for r in rows if "total" in r]
    missing = sum(r.get("blocked") == "no fills" for r in rows)
    if not complete:
        return dict(completed=0, no_fills=missing)
    dd = sorted(-D(r["drawdown"]) for r in complete)
    return dict(
        completed=len(complete), positive=sum(D(r["total"]) > 0 for r in complete),
        no_fills=missing, all_cash=sum(D(r["exposure"]) == 0 for r in complete),
        total=median(D(r["total"]) for r in complete), drawdown=median(dd),
        p90=dd[(9*len(dd)-1)//10], worst=dd[-1],
        costs=median(D(r["costs"]["friction"]) for r in complete),
        exposure=median(D(r["exposure"]) for r in complete),
        budget=median(D(r["mean_budget"]) for r in complete),
    )


def compare(control, variant, common):
    ret, risk, fees = [], [], []
    for i in common:
        x, y = control[i], variant[i]
        ret.append(D(y["total"])-D(x["total"]))
        risk.append(D(y["drawdown"])-D(x["drawdown"]))
        fees.append(D(y["costs"]["friction"])-D(x["costs"]["friction"]))
    if not ret:
        return dict(n=0)
    return dict(
        n=len(ret), return_gain=median(ret), risk_gain=median(risk), added_cost=median(fees),
        both=sum(x > 0 and y > 0 for x, y in zip(ret, risk, strict=True)),
        higher=sum(x > 0 for x in ret), safer=sum(y > 0 for y in risk),
    )


def summary(data):
    valid = {
        key: {i for i, row in enumerate(rows) if "total" in row}
        for key, rows in data.items()
    }
    if set(data) != set(income.ARMS) or any(len(rows) != 60 for rows in data.values()):
        raise ValueError("incomplete window")
    shared = sorted(set.intersection(*valid.values()))
    return {
        name: dict(
            **describe(rows), paired=compare(
                data["trend"], rows, sorted(valid[name] & valid["trend"]),
            ),
            common=compare(data["trend"], rows, shared),
        )
        for name, rows in data.items()
    }


def advance_accounts(con, market, facts, states, plans, days, prior):
    # The older fill-key export assumes normal status even for sales. This experiment
    # requires normal status on purchases, and audits all trades in the account itself.
    for (clock, i, name, _), state in states.items():
        weights = paired.scheduled(plans, clock, i, name, days, prior)
        state.step(con, market, days, weights, facts)


def window_summary(number, sessions, accounts):
    ends = carry.month_ends(sessions)
    checks, scenarios = [], {}
    if len(sessions) != LENGTH or len(accounts) != 960:
        raise ValueError("unexpected fresh account panel")
    for mode in experiment.MODES:
        results = {}
        for name in income.ARMS:
            series = results[name] = []
            for i in range(60):
                state = accounts[60, i, name, mode]
                row = state.outcome(sessions, sessions[i::60], ends)
                if ("blocked" in row) == ("total" in row):
                    raise ValueError("ambiguous account outcome")
                if "total" in row:
                    attribution.activity(state.book, sessions, i, row)
                    state.book.sectors(row)
                checks.append(((60, i, name, mode), replay.digest(row)))
                series.append(row)
        scenarios[mode] = summary(results)
    return dict(
        number=number, start=sessions[0], end=sessions[-1], sessions=len(sessions),
        calendar_sha256=replay.digest(sessions), rows_sha256=replay.digest(sorted(checks)),
        trend_sha256=replay.digest(sorted(row for row in checks if row[0][2] == "trend")),
        outcomes=len(checks), scenarios=scenarios,
    )


class Replay:
    def __init__(self, tape):
        self.tape = tape
        self.ratios = {}
        self.sources = []
        self.full = {}
        self.active = {}
        self.fresh = []
        self.latest = None
        self.plans = {}
        self.elapsed = 0
        self.window = None

    def details(self, state):
        return {}

    def requested(self):
        """Use the union of live and pending names only to provision data, never for ranking."""
        return dict(enumerate((*self.full.values(), *self.active.values())))

    def step(self, con, market, facts, states, start, left, right):
        tape = self.tape[start:right]
        current = tape[left-start:]
        days = [d for d, _ in current]
        plans = income.schedules(tape, self.ratios)
        advance_accounts(con, market, facts, states, {(60, 0): plans}, days, left-start)
        if start == 0 or right == start+LENGTH:
            self.plans[start] = dict(
                sha256=replay.digest(list(plans.items())),
                changed={
                    name: sum(row[name] != row["trend"] for row in plans.values())
                    for name in income.ARMS
                },
            )

    def advance(self, con, market, catalog, days, digest):
        first, stop = self.elapsed, self.elapsed+len(days)
        portion = self.tape[first:stop]
        if [d for d, _ in portion] != days or self.ratios.keys() & set(days):
            raise ValueError("date gap or duplicate income panel")
        events, history = income.read_events(con, portion)
        values, counts, scores = income.observations(portion, catalog, market[0], events)
        if sum(counts.values()) != sum(len(entries) for _, entries in portion):
            raise ValueError("unclassified income factor")
        self.ratios.update(values)
        facts = suspended.sources(con, market[0], days)
        if facts.sha256 != digest:
            raise ValueError("different suspension terms")
        if not self.full:
            self.full = experiment.accounts(catalog, income.ARMS)
        self.step(con, market, facts, self.full, 0, first, stop)
        for number, start, left, right in membership(first, stop):
            if left == start:
                if self.active or number != len(self.fresh)+1:
                    raise ValueError("previous account not closed")
                self.active = experiment.accounts(catalog, income.ARMS)
                self.window = number
            if self.window != number or not self.active:
                raise ValueError("lost window state")
            self.step(con, market, facts, self.active, start, left, right)
            if right == start+LENGTH:
                sessions = [d for d, _ in self.tape[start:right]]
                self.fresh.append(window_summary(number, sessions, self.active))
                if number == 9:
                    self.latest = self.active
                self.active = {}
                self.window = None
        if (
            income.read_events(con, portion)[1] != history
            or suspended.sources(con, market[0], days).sha256 != digest
        ):
            raise ValueError("source changed within window")
        self.sources.append(dict(
            start=days[0], end=days[-1], events_sha256=history, scores_sha256=scores,
            classified=counts,
        ))
        self.elapsed = stop

    def review(self, days, past, anchor):
        if (
            self.elapsed != 2210 or len(self.ratios) != 2210 or self.active
            or len(self.fresh) != 9 or not self.latest or len(self.plans) != 10
            or [d for d, _ in self.tape] != days
        ):
            raise ValueError("incomplete independent account series")
        periods = {
            name: experiment.results(name, sessions, states, past, anchor, self)
            for name, sessions, states in (
                ("continuous", days, self.full), ("recent", days[-LENGTH:], self.latest),
            )
        }
        if (
            self.fresh[-1]["rows_sha256"] != periods["recent"]["rows_sha256"]
            or sum(s["checked"] for s in periods.values()) != 480
        ):
            raise ValueError("last window differs from the recent account")
        counts = sum((s["classified"] for s in self.sources), Counter())
        return dict(
            research_only=True, ex_post=True, pit_verified=False, tradability_verified=False,
            survivorship_bias_resolved=False, version=VERSION, plan=PLAN,
            anchor_sha256=attribution.SHA256, periods=periods, windows=self.fresh,
            design=dict(sources=self.sources, plans=self.plans, classified=counts),
            **{k: anchor[k] for k in (
                "ranks_sha256", "market_sha256", "release", "status_sha256",
                "catalog_sha256", "suspensions",
            )},
        )


def run():
    anchor, past, frozen, days, store, files, tape = attribution.current()
    if len(days) != 2210:
        raise ValueError("unexpected market length")
    study = Replay(tape)
    history = None
    for label in paired.study.PERIODS:
        with duckdb.connect(config={
            "threads": 2, "memory_limit": "3GB", "max_temp_directory_size": "0B",
        }) as con, original.market_segment(
            con, store, label, frozen["periods"][label], tape, study.elapsed,
            study.requested(), days,
        ) as (catalog, market, block):
            # Only the source checksum crosses partitions. No future cash enters the scores.
            current = income.read_events(con, tape)[1]
            if history is not None and current != history:
                raise ValueError("changed full distribution history")
            history = current
            study.advance(con, market, catalog, block, anchor["suspensions"][label])
            if income.read_events(con, tape)[1] != history:
                raise ValueError("changed full distribution history")
    if carry.verify_status() != days or replay.verified_files(store, paired.ref.RELEASE) != files:
        raise ValueError("changed market or dated security status")
    return dict(**study.review(days, past, anchor), history_sha256=history)


if __name__ == "__main__":
    print(json.dumps(run(), default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
