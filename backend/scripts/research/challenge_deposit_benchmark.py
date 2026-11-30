"""Compare redeemable time deposits with frozen, zero-interest ETF research books."""

from __future__ import annotations

import json
from bisect import bisect_left
from calendar import monthrange
from dataclasses import asdict, dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from hashlib import sha256
from pathlib import Path
from statistics import median

import duckdb

from scripts.research.challenge_511010_allocation import (
    HORIZONS,
    INITIAL_CASH,
    REVIEW_INTERVAL,
    Inputs,
    inputs,
    measure,
    run_window,
)
from scripts.research.challenge_511010_stress_limit import run_book

CENT = Decimal("0.01")
ETF_BOOKS = ("equity_10", "bond_40", "equity_10_bond_40", "stress_limit")
TERMS = (3, 12)
CASH_DEPOSIT_ALLOCATION = Decimal("0.20")
RATE_FILE = Path(__file__).with_name("examples") / "boc_deposit_rates_202611.json"
RATE_SHA256 = "30ac4a10e28077e2c4ccb8425a9349b792bc45762912e54993d63b914cc5ffde"


@dataclass(frozen=True)
class Quote:
    effective: date
    demand_pct: Decimal
    three_month_pct: Decimal
    one_year_pct: Decimal


class RateTable:
    def __init__(self, quotes: list[Quote]) -> None:
        self.quotes = tuple(quotes)
        self.dates = tuple(quote.effective for quote in quotes)
        if not self.dates or self.dates != tuple(sorted(set(self.dates))):
            raise ValueError("rate dates must be nonempty, unique and increasing")

    def as_of(self, day: date) -> Quote:
        # The archived notices have no verified intraday timestamps.
        index = bisect_left(self.dates, day) - 1
        if index < 0:
            raise ValueError(f"no verified rate as of {day}")
        return self.quotes[index]


def load_rates() -> RateTable:
    snapshot = json.loads(RATE_FILE.read_text(encoding="utf-8"))
    canonical = json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()
    if sha256(canonical).hexdigest() != RATE_SHA256:
        raise ValueError("the reviewed deposit benchmark snapshot has changed")
    return RateTable([Quote(date.fromisoformat(row["effective_on"]), Decimal(row["demand_pct"]),
                            Decimal(row["three_month_pct"]), Decimal(row["one_year_pct"]))
                      for row in snapshot["quotes"]])


def maturity(start: date, months: int) -> date:
    year, month = divmod(start.year * 12 + start.month - 1 + months, 12)
    return date(year, month + 1, min(start.day, monthrange(year, month + 1)[1]))


def redeemable_curve(
    days: list[date], rates: RateTable, months: int, *, allocation: Decimal = Decimal(1),
    include_early_interest: bool = True, starting_cash: Decimal = INITIAL_CASH,
) -> list[Decimal]:
    """Open at the next shared trading date and roll principal and interest at maturity."""
    if months not in TERMS:
        raise ValueError("expected a three-month or one-year term")
    principal = starting_cash * allocation
    cash = starting_cash - principal
    values = [starting_cash]
    if len(days) < 2:
        return values
    opened = days[1]
    due = maturity(opened, months)
    for day in days[1:]:
        while due <= day:
            quote = rates.as_of(opened)
            locked_pct = quote.three_month_pct if months == 3 else quote.one_year_pct
            interest = principal * locked_pct * months / 1200
            principal += interest.quantize(CENT, rounding=ROUND_HALF_UP)
            opened = due
            due = maturity(opened, months)
        redeemable = cash + principal
        if include_early_interest:
            elapsed = (day - opened).days
            interest = principal * rates.as_of(day).demand_pct * elapsed / 36000
            redeemable += interest.quantize(CENT, rounding=ROUND_HALF_UP)
        values.append(redeemable)
    return values


def deposit_metrics(values: list[Decimal]) -> dict:
    peak = values[0]
    max_drawdown = Decimal(0)
    for value in values:
        peak = max(peak, value)
        max_drawdown = max(max_drawdown, 1 - value / peak)
    return {"terminal": values[-1], "max_drawdown": max_drawdown}


def etf_metrics(market: Inputs, start: int, end: int, book: str) -> dict:
    if book == "stress_limit":
        result = run_book(market, start, end, book, 15, 0)
    else:
        result = run_window(market, start, end, book, 15, 0)
    return {
        "terminal": result.final_equity,
        "max_drawdown": measure(result, end - start).max_drawdown,
        "trades": len(result.trades),
    }


def summarize_spreads(spreads: list[Decimal]) -> dict:
    return {
        "windows": len(spreads),
        "beat_deposit": sum(value > 0 for value in spreads),
        "median_spread": median(spreads),
        "worst_spread": min(spreads),
    }


def compare(market: Inputs, rates: RateTable) -> dict:
    start, last = market.review_offset, len(market.days) - 1
    days = market.days[start:]
    deposits = {months: redeemable_curve(days, rates, months) for months in TERMS}
    continuous = {
        "deposits": {months: deposit_metrics(values) for months, values in deposits.items()},
        "deposit_20pct": {months: deposit_metrics(redeemable_curve(
            days, rates, months, allocation=CASH_DEPOSIT_ALLOCATION,
        )) for months in TERMS},
        "etfs": {book: etf_metrics(market, start, last, book) for book in ETF_BOOKS},
    }
    # Revalue the same book without any rate rows after a sampled observation date.
    rate_cutoffs = {quote.effective for quote in rates.quotes}
    cutoffs = {index for index in range(1, len(days)) if index % 240 == 0
               or any(days[index - 1] <= cutoff < days[index] for cutoff in rate_cutoffs)}
    for index in sorted(cutoffs):
        prefix = RateTable([quote for quote in rates.quotes if quote.effective <= days[index]])
        for months, values in deposits.items():
            if redeemable_curve(days[:index + 1], prefix, months) != values[:index + 1]:
                raise ValueError(f"later rates changed the {months}-month curve on {days[index]}")

    rolling = {}
    for horizon in HORIZONS:
        spreads = {(book, months): [] for book in ETF_BOOKS for months in TERMS}
        partial_spreads = {months: [] for months in TERMS}
        for anchor in range(start, last - horizon + 1, REVIEW_INTERVAL):
            end = anchor + horizon
            dates = market.days[anchor:end + 1]
            redeems = {months: redeemable_curve(dates, rates, months)[-1] for months in TERMS}
            terminals = {book: etf_metrics(market, anchor, end, book)["terminal"]
                         for book in ETF_BOOKS}
            for book, terminal in terminals.items():
                for months in TERMS:
                    spreads[book, months].append(terminal - redeems[months])
            for months in TERMS:
                partial = redeemable_curve(dates, rates, months, allocation=CASH_DEPOSIT_ALLOCATION)
                partial_spreads[months].append(terminals["stress_limit"] - partial[-1])
        rolling[horizon] = {
            book: {months: summarize_spreads(spreads[book, months]) for months in TERMS}
            for book in ETF_BOOKS
        }
        rolling[horizon]["stress_limit_vs_deposit_20pct"] = {
            months: summarize_spreads(values) for months, values in partial_spreads.items()
        }
    return {
        "start": days[0], "first_open": days[1], "end": days[-1],
        "bond_snapshot_sha256": market.bond_sha256,
        "rate_prefix_checks": len(cutoffs) * len(TERMS),
        "continuous": continuous,
        "rolling": rolling,
    }


def main() -> None:
    rates = load_rates()
    with duckdb.connect("data/stock_master.duckdb", read_only=True) as connection:
        market = inputs(connection)
    report = {**compare(market, rates), "rate_snapshot_sha256": RATE_SHA256,
              "last_reviewed_rate": asdict(rates.quotes[-1])}
    print(json.dumps(report, indent=2, default=str))


if __name__ == "__main__":
    main()
