"""Recheck held names, preserving the original untaxed and flat-tax controls only here."""

import json
from collections import Counter
from decimal import Decimal as D
from pathlib import Path
from statistics import median

import duckdb

from app.backtest.performance import BacktestPerformanceAnalyzer
from scripts.research import (
    main_board_exit as interim,
    measure_main_board_risk as risk,
    replay_main_board_windows as w,
)

PLAN = "b8076fa"
ARCHIVE = "20261228-1059-main-board-fresh.json"
SHA256 = "41de0bad2b0a6ed2e5d0c47375d52bbb4a9d910a137cc3e6841e668ee4d4155b"
VERSION = "main-board-interim-exit-v1"
CLOCKS = {"fast": 20, "slow": 60, "exit": 60}


def make(catalog):
    return {
        (label, i, mode): (interim.account if label == "exit" else w.paired.Account)(mode, catalog)
        for label in CLOCKS for i in range(60) for mode in w.attribution.MODES
    }


def step(con, states, market, facts, tape, prior, days, signs):
    plans = w.paired.strategies(tape[:prior+len(days)])
    for (label, i, _), state in states.items():
        if state.failure:
            continue
        weights = w.paired.scheduled(plans, CLOCKS[label], i, "trend", days, prior)
        if label == "exit":
            state.book.signs = signs
        state.step(con, market, days, weights, facts)
        if label == "exit":
            state.book.signs = None


def tail(days, baseline, changed):
    old = [p.total_equity for p in baseline.daily]
    new = [p.total_equity for p in changed.daily]
    draw = risk.underwater(old)
    a, b = draw["peak"], draw["trough"]
    if a is None:
        return None
    if 1-old[b]/old[a] != draw["maximum"]:
        raise ValueError("incorrect peak-to-trough interval")
    return dict(peak=days[a], trough=days[b], old=old[b]/old[a]-1, new=new[b]/new[a]-1)


def passed(a, b, net):
    return bool(
        net["n"] and net["return_gain"] > 0
        and b["p90"] < a["p90"] and b["worst"] < a["worst"]
    )


def comparison(days, states, mode, control, reference):
    panel = {k: [] for k in CLOCKS}
    proof, audits, common = [], Counter(), []
    ends = w.carry.month_ends(days)
    failures = {k: Counter() for k in CLOCKS}
    for i in range(60):
        first = w.original.first_batch(states["slow", i, mode], days[i])
        for name, clock in CLOCKS.items():
            state = states[name, i, mode]
            if w.original.first_batch(state, days[i]) != first:
                raise ValueError("unmatched first decision")
            row = state.outcome(days, days[i::clock], ends)
            if (
                name != "exit" and reference is not None
                and row != reference[clock, i, "trend", mode]
            ):
                raise ValueError("prior account drift")
            if ("blocked" in row) == ("total" in row):
                raise ValueError("ambiguous outcome")
            if "blocked" in row:
                failures[name][row["blocked"]] += 1
            else:
                values, _ = w.attribution.levels(state.book.daily, days)
                if w.replay.digest(values) != row["equity_sha256"]:
                    raise ValueError("different closing ledger")
                if name == "exit":
                    checks = state.book.verification()
                    audits.update(checks)
                    proof.append((i, checks, w.replay.digest(state.book.events)))
            panel[name].append(row)
        if all("total" in v[i] for v in panel.values()):
            common.append(i)
    if control is not None:
        for name in ("fast", "slow"):
            if {k: str(v) for k, v in w.fresh.describe(panel[name]).items()} != {
                k: str(v) for k, v in control[mode]["rules"][name].items()
            }:
                raise ValueError("different 240-session summary")
    output = dict(
        population={k: w.fresh.describe(v) for k, v in panel.items()}, blocked=failures,
        sha256=w.replay.digest(panel), checks=audits, observations_sha256=w.replay.digest(proof),
        n=len(common), passes=False,
    )
    if not common:
        return output
    slow, changed = panel["slow"], panel["exit"]
    delta = w.contrast(slow, changed, common)
    against_fast = w.fresh.compare(panel["fast"], changed, common)
    worst = min(common, key=lambda i: D(slow[i]["drawdown"]))
    interval = tail(days, states["slow", worst, mode].book, states["exit", worst, mode].book)
    if interval and interval["old"] != D(slow[worst]["drawdown"]):
        raise ValueError("tail drawdown drift")
    sr = []
    for i in common:
        left, right = [
            BacktestPerformanceAnalyzer().analyze_equity(
                initial_cash=w.attribution.small.CASH,
                equities=[p.total_equity for p in states[k, i, mode].book.daily],
            ).sharpe_ratio for k in ("slow", "exit")
        ]
        if left is not None and right is not None:
            sr.append(right-left)
    output.update(
        passes=passed(delta["before"], delta["after"], against_fast),
        fast=against_fast, slow=delta, sharpe_n=len(sr), sharpe_gain=median(sr) if sr else None,
        worst_offset=worst, interval=interval, offsets=common,
    )
    return output


def summarize(days, states, control=None, reference=None):
    return dict(
        start=days[0], end=days[-1], sessions=len(days), calendar_sha256=w.replay.digest(days),
        scenarios={
            mode: comparison(days, states, mode, control, reference) for mode in w.attribution.MODES
        },
    )


def run():
    anchor, past, frozen, days, store, files, tape = w.attribution.current()
    doc = w.paired.risk.read_archive((Path("data/backtests") / ARCHIVE).read_bytes(), SHA256)
    if (
        doc["version"] != w.VERSION or doc["anchor_sha256"] != w.attribution.SHA256
        or len(doc["windows"]) != 9 or len(days) != 2210
    ):
        raise ValueError("unverified window controls")
    prior = {
        k: w.paired.index(anchor["periods"][k], earlier=w.paired.index(past["periods"][k]))
        for k in ("recent", "continuous")
    }
    long, short, windows, segments, elapsed = {}, {}, [], {}, 0
    for label in w.paired.study.PERIODS:
        with duckdb.connect(config={
            "threads": 2, "memory_limit": "3GB", "max_temp_directory_size": "0B",
        }) as con, w.original.market_segment(
            con, store, label, frozen["periods"][label], tape, elapsed,
            dict(enumerate((*long.values(), *short.values()))), days, keep_momentum=True,
        ) as (catalog, market, block):
            stop = elapsed+len(block)
            facts = w.suspended.sources(con, market[0], block)
            if facts.sha256 != anchor["suspensions"][label]:
                raise ValueError("unverified suspension facts")
            signs, segments[label] = interim.observations(con, tape[elapsed:stop])
            if not long:
                long = make(catalog)
            step(con, long, market, facts, tape, elapsed, block, signs)
            for n, start, left, right in w.fresh.membership(elapsed, stop):
                if left == start:
                    if short or n != len(windows)+1:
                        raise ValueError("unexpected reset")
                    short = make(catalog)
                step(
                    con, short, market, facts, tape[start:right],
                    left-start, days[left:right], signs,
                )
                if right == start+w.fresh.LENGTH:
                    control = doc["windows"][n-1]
                    row = summarize(
                        days[start:right], short, control["scenarios"],
                        prior["recent"] if n == 9 else None,
                    )
                    if row["calendar_sha256"] != control["calendar_sha256"]:
                        raise ValueError("window calendar changed")
                    windows.append(dict(number=n, **row))
                    short = {}
            if w.suspended.sources(con, market[0], block).sha256 != facts.sha256:
                raise ValueError("changed settlement")
            elapsed = stop
    if (
        elapsed != len(days) or short or len(windows) != 9 or days != w.carry.verify_status()
        or files != w.replay.verified_files(store, w.paired.ref.RELEASE)
    ):
        raise ValueError("incomplete run")
    successes = {
        k: sum(row["scenarios"][k]["passes"] for row in windows) for k in w.attribution.MODES
    }
    return dict(
        research_only=True, ex_post=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, version=VERSION, plan=PLAN, controls_sha256=SHA256,
        segments=segments, windows=windows,
        continuous=summarize(days, long, None, prior["continuous"]),
        successes=successes, supports_exit=min(successes[m] for m in ("base", "stress")) >= 5,
        dividend_model="legacy_zero_or_20pct_at_ex_date",
        **{k: anchor[k] for k in (
            "ranks_sha256", "market_sha256", "release", "status_sha256", "catalog_sha256",
            "suspensions",
        )},
    )


if __name__ == "__main__":
    print(json.dumps(run(), default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
