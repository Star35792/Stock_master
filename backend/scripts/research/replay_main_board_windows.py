"""Pair fast and slow rebalance cycles from independent cash starts, without parameter search."""

import json
from decimal import Decimal as D
from pathlib import Path
from statistics import median

import duckdb

from scripts.research import (
    attribute_main_board_returns as attribution,
    match_main_board_starts as paired,
    replay_dynamic_stock_pool as replay,
    replay_main_board as original,
    replay_main_board_income as fresh,
    replay_small_stock_continuous as carry,
    stock_suspension_ledger as suspended,
)

PLAN = "d58536d"
VERSION = "main-board-cash-restarts-v1"
ARCHIVE = "20261228-1053-main-board-income.json"
SHA256 = "65049cea78f52854f257bf930b84e0ac2ca24b97ca5bd4cb1b166865f550546f"
RULES = {
    "fast": (20, "trend"), "slow": (60, "trend"),
    "fast_half": (20, "half"), "slow_half": (60, "half"),
}
CONTRASTS = {
    "frequency": ("fast", "slow"), "half_frequency": ("fast_half", "slow_half"),
    "budget": ("slow_half", "slow"),
}


def states_for(catalog):
    return {
        (clock, i, name, mode): paired.Account(mode, catalog)
        for clock, name in RULES.values() for i in range(60) for mode in attribution.MODES
    }


def contrast(left, right, ids):
    """Positive cost savings exclude dividend tax and already include the impact charge."""
    result = fresh.compare(left, right, ids)
    if not ids:
        return result
    x, y = [left[i] for i in ids], [right[i] for i in ids]
    delta, savings, other, trades, exposure = [], [], [], [], []
    for a, b in zip(x, y, strict=True):
        net = D(b["final"])-D(a["final"])
        cost = D(a["costs"]["friction"])-D(b["costs"]["friction"])
        delta.append(net)
        savings.append(cost)
        other.append(net-cost)
        trades.append(D(a["trades"])-D(b["trades"]))
        exposure.append(D(b["exposure"])-D(a["exposure"]))
    if median(savings) != -result.pop("added_cost"):
        raise ValueError("cost direction changed")
    return dict(
        **result, net=median(delta), savings=median(savings), residual=median(other),
        fewer_trades=median(trades), exposure_change=median(exposure),
        before=fresh.describe(x), after=fresh.describe(y),
    )


def scenario(panel):
    if set(panel) != set(RULES) or any(len(rows) != 60 for rows in panel.values()):
        raise ValueError("incomplete fresh window")
    valid = {k: {i for i, row in enumerate(v) if "total" in row} for k, v in panel.items()}
    common = sorted(set.intersection(*valid.values()))
    comparisons = {}
    for label, (a, b) in CONTRASTS.items():
        ids = sorted(valid[a] & valid[b])
        comparisons[label] = dict(
            paired=contrast(panel[a], panel[b], ids),
            common=contrast(panel[a], panel[b], common),
        )
    return dict(
        rules={k: fresh.describe(v) for k, v in panel.items()},
        comparisons=comparisons,
    )


def outcomes(days, states, earlier=None):
    """Validate both the matching first batches and the daily identity of a completed path."""
    if len(days) != fresh.LENGTH or len(states) != 960:
        raise ValueError("unexpected window or account size")
    ends, history, scenarios = carry.month_ends(days), [], {}
    for mode in attribution.MODES:
        panel = {}
        for label, (clock, name) in RULES.items():
            rows = panel[label] = []
            for i in range(60):
                key = clock, i, name, mode
                state = states[key]
                if clock == 60:
                    first = original.first_batch
                    if first(state, days[i]) != first(states[20, i, name, mode], days[i]):
                        raise ValueError("different first orders or executions")
                row = state.outcome(days, days[i::clock], ends)
                if earlier is not None and row != earlier[key]:
                    raise ValueError("changed recent account")
                if ("blocked" in row) == ("total" in row):
                    raise ValueError("ambiguous account")
                if "total" in row:
                    values, _ = attribution.levels(state.book.daily, days)
                    if (
                        D(row["final"]) != values[-1]
                        or replay.digest(values) != row["equity_sha256"]
                        or any(D(row[k]) != v for k, v in attribution.describe(values).items())
                        or row["costs"]["buy"] != row["audit"].get("buy_normal", 0)
                    ):
                        raise ValueError("incorrect balances or permission")
                history.append((key, replay.digest(row)))
                rows.append(row)
        scenarios[mode] = scenario(panel)
    trend = [(k, v) for k, v in history if k[0] == 60 and k[2] == "trend"]
    return dict(
        start=days[0], end=days[-1], calendar_sha256=replay.digest(days),
        outcomes=len(history), scenarios=scenarios, rows_sha256=replay.digest(sorted(history)),
        trend_sha256=replay.digest(sorted(trend)),
        prior_rows=len(history) if earlier is not None else 0,
    )


def verify_window(item, result, number):
    if (
        number != item["number"] or len(item["scenarios"]) != 4 or item["outcomes"] != 960
        or item["sessions"] != fresh.LENGTH
        or any(str(result[k]) != item[k] for k in (
            "start", "end", "calendar_sha256", "trend_sha256",
        ))
        or result["prior_rows"] != (960 if number == 9 else 0)
    ):
        raise ValueError("different independent trend account")
    for mode in attribution.MODES:
        prior = item["scenarios"][mode]["trend"]
        slow = result["scenarios"][mode]["rules"]["slow"]
        if {k: str(v) for k, v in slow.items()} != {
            k: str(v) for k, v in prior.items() if k not in ("paired", "common")
        }:
            raise ValueError("different trend summary")


class Windows:
    def __init__(self, tape, controls, latest):
        self.tape, self.controls, self.latest = tape, controls, latest
        self.active = {}
        self.start = None
        self.done = []
        self.elapsed = 0

    def process(self, con, market, catalog, days, facts):
        first, stop = self.elapsed, self.elapsed+len(days)
        if [d for d, _ in self.tape[first:stop]] != days:
            raise ValueError("misaligned date partition")
        for number, start, left, right in fresh.membership(first, stop):
            if start == left:
                if self.active or self.start is not None or number != len(self.done)+1:
                    raise ValueError("unexpected fresh start")
                self.active = states_for(catalog)
                self.start = start
            if start != self.start or not self.active:
                raise ValueError("lost account state")
            prefix = self.tape[start:right]
            current = days[left-first:right-first]
            plans = paired.strategies(prefix)
            fresh.advance_accounts(con, market, facts, self.active, plans, current, left-start)
            if right == start+fresh.LENGTH:
                session = [d for d, _ in prefix]
                summary = outcomes(session, self.active, self.latest if number == 9 else None)
                verify_window(self.controls[number-1], summary, number)
                self.done.append(dict(number=number, **summary))
                self.active, self.start = {}, None
        self.elapsed = stop


def run():
    anchor, past, frozen, days, store, files, tape = attribution.current()
    control = paired.risk.read_archive((Path("data/backtests") / ARCHIVE).read_bytes(), SHA256)
    if (
        control["version"] != fresh.VERSION or control["plan"] != fresh.PLAN
        or control["anchor_sha256"] != attribution.SHA256 or len(control["windows"]) != 9
        or len(days) != 2210 or any(control[k] != anchor[k] for k in (
            "research_only", "pit_verified", "tradability_verified", "survivorship_bias_resolved",
            "ranks_sha256", "market_sha256", "release", "status_sha256", "catalog_sha256",
            "suspensions",
        ))
    ):
        raise ValueError("not the verified comparison source")
    latest = paired.index(
        anchor["periods"]["recent"], earlier=paired.index(past["periods"]["recent"]),
    )
    study = Windows(tape, control["windows"], latest)
    for label in paired.study.PERIODS:
        with duckdb.connect(config={
            "threads": 2, "memory_limit": "3GB", "max_temp_directory_size": "0B",
        }) as con, original.market_segment(
            con, store, label, frozen["periods"][label], tape, study.elapsed,
            study.active, days,
        ) as (catalog, market, block):
            facts = suspended.sources(con, market[0], block)
            if facts.sha256 != anchor["suspensions"][label]:
                raise ValueError("changed settlement source")
            study.process(con, market, catalog, block, facts)
            if suspended.sources(con, market[0], block).sha256 != facts.sha256:
                raise ValueError("changed suspension terms")
    if (
        study.elapsed != len(days) or study.active or len(study.done) != 9
        or carry.verify_status() != days
        or replay.verified_files(store, paired.ref.RELEASE) != files
    ):
        raise ValueError("incomplete windows or changed sources")
    return dict(
        research_only=True, ex_post=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, version=VERSION, plan=PLAN, windows=study.done,
        anchor_sha256=attribution.SHA256, controls_sha256=SHA256,
        **{k: anchor[k] for k in (
            "ranks_sha256", "market_sha256", "release", "status_sha256", "catalog_sha256",
            "suspensions",
        )},
    )


if __name__ == "__main__":
    print(json.dumps(run(), default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
