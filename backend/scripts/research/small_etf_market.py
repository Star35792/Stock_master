"""Fixed trusted stock, treasury and gold ETF intersection for small-account research."""

import json
from collections import deque
from dataclasses import dataclass
from datetime import date
from decimal import Decimal as D
from fractions import Fraction
from statistics import pstdev
from types import SimpleNamespace

import duckdb

from app.backtest.cash_dividend import ResearchCashDividend
from app.repositories.research_read import WarmResearchReadRepository
from app.services.backtest_snapshot import _build_market_snapshot
from scripts.research import (
    challenge_511010_allocation as joint,
    challenge_etf_trend as equity,
    replay_dynamic_stock_pool as replay,
)

STOCK, BOND, GOLD = SYMBOLS = (equity.SYMBOL, joint.BOND, "518880.SH")
START, END = date(2013, 7, 29), date(2026, 11, 20)
MATCHED = date(2017, 11, 20)
LOOKBACK, INTERVAL, LOT = 60, 20, 100
CASH = D("50000")
QUARTER, BUDGET = D(".25"), D(".75")
GOLD_SOURCE = "sse_518880_reconciled"
HASHES = {
    STOCK: "4ebd7ab16047a93d4938c7081dd03686a34598904e431d6560e04a12be94832e",
    BOND: "3470a0f337e39a47f7496ca7fe7868ee6c9e21be482de1e06a84dfa45392bc22",
    GOLD: "545b41b2f7924f5ce4e64166caedb125e9c05452742aa89277e7cf69f76900f9",
}
FIXED = {
    "equity75": (BUDGET, D(), D()),
    "equity50": (D(".50"), D(), D()),
    "equity25": (QUARTER, D(), D()),
    "no_gold": (QUARTER, QUARTER, D()),
    "no_bond": (QUARTER, D(), QUARTER),
    "equal": (QUARTER, QUARTER, QUARTER),
}
RULES = (*FIXED, "inverse")


@dataclass(frozen=True)
class Market:
    days: list[date]
    bars: dict[str, list[SimpleNamespace]]
    actions: list[ResearchCashDividend]


def validate_bars(bars, symbol, days):
    if not days or days != sorted(set(days)) or [b.trade_date for b in bars] != days:
        raise ValueError("unmatched fund calendar")
    for bar in bars:
        if (
            bar.symbol != symbol or bar.security_type != "etf" or bar.adjust_type != "none"
            or bar.is_suspended is not False or not bar.selected_raw_id
            or bar.quality_status != "trusted" or bar.is_suspect
            or not bar.volume or not bar.amount or bar.volume <= 0 or bar.amount <= 0
            or any(
                not isinstance(p, D) or not p.is_finite() or p <= 0 or p % equity.ETF_TICK
                for p in (bar.open, bar.low, bar.high, bar.close)
            )
            or not bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high
        ):
            raise ValueError("untrusted, untraded or off-tick ETF observation")


def load(con):
    # First check the longer reference histories, then bind all three common intervals.
    earlier = joint.inputs(con)
    days = earlier.days[earlier.days.index(START):]
    if len(days) != 3237 or days[-1] != END or days[LOOKBACK] != date(2013, 10, 30):
        raise ValueError("unexpected intersection of fund histories")
    repo = WarmResearchReadRepository(con)
    observed, events = {}, []
    for symbol in SYMBOLS:
        keys = dict(symbols=[symbol], start_date=START, end_date=END)
        bars = repo.list_daily_bars(**keys, adjust_type="none", enrich_price_limits=False)
        calendar = repo.load_execution_calendar(**keys)
        actions = repo.list_corporate_actions(**keys)
        validate_bars(bars, symbol, days)
        identity = _build_market_snapshot(
            **keys, bars=bars, corporate_actions=actions, execution_calendar=calendar,
        )
        if calendar[symbol] != days or identity["sha256"] != HASHES[symbol]:
            raise ValueError("changed ETF inputs")
        if symbol == GOLD and (actions or any(b.source_name != GOLD_SOURCE for b in bars)):
            raise ValueError("changed gold publication")
        dividends = {}
        for row in actions:
            if (
                row.action_type != "cash_dividend"
                or not row.record_date < row.ex_date < row.payment_date
                or {row.record_date, row.ex_date, row.payment_date} - set(days)
                or row.ex_date in dividends or row.cash_dividend <= 0
                or any(getattr(row, k) not in (0, None) for k in (
                    "bonus_share_ratio", "transfer_share_ratio",
                    "rights_issue_ratio", "split_ratio",
                ))
            ):
                raise ValueError("invalid distribution or date")
            dividends[row.ex_date] = row.cash_dividend
            events.append(ResearchCashDividend(
                symbol, row.record_date, row.ex_date, row.payment_date, row.cash_dividend,
            ))
        observed[symbol] = equity.with_etf_limits(bars, dividends)
    if (
        len(events) != 19 or set(events) != {x for x in earlier.dividends if x.record_date >= START}
    ):
        raise ValueError("ETF distributions differ from reviewed history")
    return Market(days, observed, events)


def verified():
    with duckdb.connect("data/stock_master.duckdb", read_only=True, config={
        "threads": 2, "memory_limit": "1GB", "max_temp_directory_size": "0B",
    }) as con:
        return load(con)


def inverse_risk(inputs):
    """Trailing 60 total returns, including only cash effective on or before each close."""
    cash = {(x.symbol, x.ex_date): x.cash_per_share for x in inputs.actions}
    samples = {s: deque(maxlen=LOOKBACK) for s in SYMBOLS}
    result = {}
    for i in range(1, len(inputs.days)):
        day = inputs.days[i]
        for s in SYMBOLS:
            prior, bar = inputs.bars[s][i-1:i+1]
            if (prior.trade_date, bar.trade_date) != (inputs.days[i-1], day):
                raise ValueError("unaligned total-return inputs")
            samples[s].append((bar.close+cash.get((s, day), D()))/prior.close-1)
        if i >= LOOKBACK:
            vol = [pstdev(samples[s]) for s in SYMBOLS]
            if any(not x.is_finite() or x <= 0 for x in vol):
                raise ValueError("undefined inverse volatility")
            # Normalize before converting back to Decimal. Rounding each inverse
            # separately can drop one whole ETF lot at an exact target boundary.
            inv = [1/Fraction(x) for x in vol]
            weights = [Fraction(BUDGET)*x/sum(inv) for x in inv]
            result[day] = tuple(D(w.numerator)/w.denominator for w in weights)
    return result


def summary(inputs, weights):
    if list(weights) != inputs.days[LOOKBACK:] or any(
        len(w) != len(SYMBOLS) or min(w) <= 0 or abs(sum(w)-BUDGET) > D("1e-20")
        for w in weights.values()
    ):
        raise ValueError("invalid volatility budget")
    details = {}
    for s in SYMBOLS:
        lots = [b.close*LOT for b in inputs.bars[s]]
        details[s] = dict(
            min_lot=min(lots), max_lot=max(lots), last_lot=lots[-1],
            over_quarter=sum(x > CASH*QUARTER for x in lots),
            distributions=sum(v.symbol == s for v in inputs.actions),
        )
    return dict(
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, start=inputs.days[0], end=inputs.days[-1],
        first=inputs.days[LOOKBACK], observations=len(inputs.days),
        calendar_sha256=replay.digest(inputs.days), market_sha256=HASHES,
        income_sha256=replay.digest(inputs.actions), inverse_sha256=replay.digest(
            list(weights.items()),
        ), symbols=details,
    )


if __name__ == "__main__":
    data = verified()
    print(json.dumps(summary(data, inverse_risk(data)), default=str, sort_keys=True))
