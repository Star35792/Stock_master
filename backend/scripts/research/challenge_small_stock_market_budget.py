"""Predetermined trend and volatility budgets. Gross benchmark levels are ex post only."""

import argparse
import json
from decimal import ROUND_HALF_UP, Decimal as D
from pathlib import Path
from statistics import mean, pstdev

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.services import csi300_history as index
from scripts.research import (
    audit_small_stock_benchmarks as benchmark,
    challenge_small_stock_drawdown as risk,
    replay_dynamic_stock_pool as replay,
    replay_small_stock_continuous as carry,
    small_stock_account as small,
)

ARCHIVE = "316d9cb7dd8d247618a314a09cc656f18ed0a205832bbce65a223955ae7257c3"
ARMS = ("trend", "volatility", "combined")
NEUTRAL = D("0.50")
SHORT, LONG = 20, 60


def allocation(history):
    """Last 61 closes only. The initial neutral window never replaces missing quotes."""
    if not history or any(not isinstance(x, D) or not x.is_finite() or x <= 0 for x in history):
        raise ValueError("invalid price history")
    if len(history) < LONG+1:
        return dict.fromkeys(ARMS, NEUTRAL)
    window = history[-LONG-1:]
    changes = [b/a-1 for a, b in zip(window[:-1], window[1:], strict=True)]
    fast, slow = pstdev(changes[-SHORT:]), pstdev(changes)
    gap = window[-1]/mean(window[1:])-1
    # Algebraically z / sqrt(1+z^2) with z = gap / (daily_sigma * sqrt(20)).
    denominator = (gap*gap + D(SHORT)*fast*fast).sqrt()
    trend = (1+gap/denominator)/2 if denominator else NEUTRAL
    vol = slow/(slow+fast) if fast+slow else NEUTRAL
    up, down = trend*vol, (1-trend)*(1-vol)
    combined = up/(up+down) if up+down else NEUTRAL
    if any(not v.is_finite() or not 0 <= v <= 1 for v in (trend, vol, combined)):
        raise ValueError("out-of-bounds budget")
    return dict(trend=trend, volatility=vol, combined=combined)


def budgets(prices, days):
    if list(prices) != days or not days or days != sorted(set(days)):
        raise ValueError("non-contiguous or unordered price calendar")
    schedules = {key: {} for key in ARMS}
    window = []
    for d in days:
        window.append(prices[d])
        window = window[-LONG-1:]
        for name, amount in allocation(window).items():
            schedules[name][d] = amount
    return schedules


def controls(*, after_replay=False):
    path = Path(settings.metadata_db_path).resolve(strict=True)
    engine = create_engine(
        f"duckdb:///{path.as_posix()}", connect_args={"read_only": True}, hide_parameters=True,
    )
    try:
        with Session(engine) as db:
            if after_replay:
                return index.verified_history(db)
            return index.price_control(db)
    finally:
        engine.dispose()


def monthly(row, levels):
    """Arithmetic monthly capture. Use the first benchmark close and include edge months."""
    if "blocked" in row:
        return None
    values = [small.CASH, *(D(v) for v in row["month_ends"])]
    if (
        len(levels) != len(values) or len(values) < 2
        or any(not v.is_finite() or v <= 0 for v in values+levels)
        or values[-1] != D(row["final"]) or values[-1]/small.CASH-1 != D(row["total"])
    ):
        raise ValueError("unaligned total return observations")
    changes = [
        (values[i]/values[i-1]-1, levels[i]/levels[i-1]-1) for i in range(1, len(levels))
    ]
    result = dict(
        positive=sum(x > 0 for x, _ in changes), months=len(changes),
        worst_month=min(x for x, _ in changes),
        worst_twelve=min(
            (values[i]/values[i-12]-1 for i in range(12, len(values))), default=None,
        ),
    )
    for key, sign in (("up", 1), ("down", -1)):
        chosen = [(x, y) for x, y in changes if sign*y > 0]
        result[key] = dict(
            count=len(chosen), ahead=sum(x > y for x, y in chosen),
            capture=sum(x for x, y in chosen)/sum(y for x, y in chosen) if chosen else None,
        )
    return result


def verify_control(report, frozen):
    if any(str(report[k]) != str(frozen[k]) for k in (
        "calendar_sha256", "market_sha256", "status_sha256", "decisions_sha256",
        "schedule_sha256", "initial_cash", "commission_rate", "minimum_commission", "fee_model",
    )):
        raise ValueError("changed experiment inputs")
    if (
        list(map(str, report["months"])) != frozen["months"]
        or [x["offset"] for x in report["phases"]] != list(range(carry.HOLD))
    ):
        raise ValueError("changed months or offsets")
    for x, y in zip(report["phases"], frozen["phases"], strict=True):
        if x["offset"] != y["offset"] or str(x["first"]) != y["first"]:
            raise ValueError("changed rebalance date")
        for mode in carry.MODES:
            account = x["accounts"][mode][carry.BASE]
            if json.loads(json.dumps(account, default=str)) != y["accounts"][mode][carry.BASE]:
                raise ValueError("continuous half-budget account drift")


def commission_check(amounts):
    """Only reprice existing fills. This comparison cannot change order sizing."""
    if any(not x.is_finite() or x <= 0 for x in amounts):
        raise ValueError("invalid filled turnover")

    def fee(rate, value):
        return max(small.MINIMUM, (rate*value).quantize(small.CENT, ROUND_HALF_UP))

    baseline = [fee(small.RATE, x) for x in amounts]
    previous = [fee(D("0.00025"), x) for x in amounts]
    return dict(
        count=len(amounts), maximum=max(amounts, default=None),
        commission=sum(baseline, D()), other_commission=sum(previous, D()),
        differing=sum(x != y for x, y in zip(baseline, previous, strict=True)),
    )


def run(decisions, study, reference):
    frozen = risk.read_archive(reference, ARCHIVE)
    prices = controls()
    days = list(prices)
    if frozen["calendar_sha256"] != replay.digest(days):
        raise ValueError("stock and index calendars differ")
    schedules = budgets(prices, days)
    report = carry.run(
        decisions, study, names=(carry.BASE, *ARMS), extra=schedules, ticket_audit=commission_check,
    )
    verify_control(report, frozen)
    for x in report["phases"]:
        for name, fees in x["tickets"].items():
            row = x["accounts"]["base"][name]
            if fees["count"] != row["trades"] or fees["commission"] != row["costs"]["commission"]:
                raise ValueError("commission audit mismatch")
    # The gross total return benchmark is available only after orders have been verified.
    rechecked, totals = controls(after_replay=True)
    if prices != rechecked or list(totals) != days:
        raise ValueError("changed benchmark series")
    levels = [totals[days[0]], *(totals[d] for d in report["months"])]
    for x, y in zip(report["phases"], frozen["phases"], strict=True):
        x["monthly"] = {}
        for mode, accounts in x["accounts"].items():
            accounts.pop(carry.BASE)
            controls_only = y["accounts"][mode]
            x["monthly"][mode] = {
                k: monthly(row, levels) for k, row in (controls_only | accounts).items()
            }
    report.update(
        reference_sha256=ARCHIVE, price_sha256=index.PRICE_HASH, other_rate=D("0.00025"),
        price_sources_sha256=index.PRICE_OBSERVATIONS, warmup=LONG,
        short=SHORT, long=LONG, neutral=NEUTRAL,
        budget_sha256={k: replay.digest(list(v.items())) for k, v in schedules.items()},
        benchmarks=dict(
            total_sha256=index.LEVEL_HASH, sources_sha256=index.HISTORY_HASH,
            price=benchmark.passive(list(prices.values())),
            gross=benchmark.passive(list(totals.values())),
            half_gross=benchmark.passive(list(totals.values()), NEUTRAL),
        ),
    )
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--decisions", type=Path, required=True)
    parser.add_argument("--study", type=Path, required=True)
    parser.add_argument("--reference", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(
        run(args.decisions.read_bytes(), args.study.read_bytes(), args.reference.read_bytes()),
        default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ))
