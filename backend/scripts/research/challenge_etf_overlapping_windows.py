"""Audit the fixed ETF/term-deposit strategy across each possible start date."""

from __future__ import annotations

import json
from bisect import bisect_right
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
from statistics import median

import duckdb

from app.backtest.engine import BacktestResult
from scripts.research.challenge_deposit_benchmark import (
    RATE_SHA256,
    RateTable,
    load_rates,
    redeemable_curve,
    summarize_spreads,
)
from scripts.research.challenge_etf_deadline_budget import bank_bases, run_candidate
from scripts.research.challenge_etf_entry_windows import (
    HORIZONS,
    LEGACY_REVIEW,
    REVIEW_INTERVAL,
    SOURCE_SHA,
    Market,
    read_market,
)
from scripts.research.challenge_etf_exit_cash_redeposit import (
    Transfer,
    add_interest,
    deposit_after_exit,
)
from scripts.research.challenge_etf_intraday_exit import Mark, drawdown, observed_paths

BPS = 15
ERAS = ((2013, 2016), (2017, 2019), (2020, 2022), (2023, 2026))


@dataclass(frozen=True)
class Window:
    offset: int
    review: date
    through: date
    strategy: Decimal
    all_deposit: Decimal
    redeposit_interest: Decimal
    max_drawdown: Decimal
    bought: bool
    deposited: bool

    @property
    def spread(self) -> Decimal:
        return self.strategy - self.all_deposit


@dataclass(frozen=True)
class PriceReplay:
    windows: dict[int, Window]
    result: BacktestResult
    marks: list[Mark]
    transfer: Transfer | None


def windows_for_anchor(
    market: Market, rates: RateTable, anchor: int, horizons: tuple[int, ...],
) -> PriceReplay:
    end = anchor + max(horizons)
    dates = market.days[anchor:end + 1]
    bank, vested = bank_bases(dates, rates)
    result, _ = run_candidate(market, anchor, end, BPS, bank, vested, dividend_aware=True)
    full_deposit = redeemable_curve(dates, rates, 12)
    _, _, raw = observed_paths(result, market.bars[anchor:end + 1], bank)
    transfer, interest = deposit_after_exit(result, rates, 1)
    values = add_interest(raw, interest)
    bought = next((trade.trade_date for trade in result.trades if trade.side == "buy"), None)
    terminal = {}
    for horizon in horizons:
        cutoff = dates[horizon]
        prefix = [mark for mark in values if mark.day <= cutoff]
        terminal[horizon] = Window(
            anchor - LEGACY_REVIEW, dates[0], cutoff, prefix[-1].equity, full_deposit[horizon],
            interest.get(cutoff, Decimal(0)), drawdown(prefix).value,
            bought is not None and bought <= cutoff,
            transfer is not None and transfer.deposited <= cutoff,
        )
    return PriceReplay(terminal, result, values, transfer)


def require_same_prefix(short: PriceReplay, full: PriceReplay, cutoff: date) -> None:
    a, b = short.result, full.result
    if (
        a.equity_curve != [row for row in b.equity_curve if row.trade_date <= cutoff]
        or a.trades != [row for row in b.trades if row.trade_date <= cutoff]
        or a.positions != [row for row in b.positions if row.trade_date <= cutoff]
        or a.execution_events != [row for row in b.execution_events if row.trade_date <= cutoff]
        or a.research_dividends != tuple(row for row in b.research_dividends
                                         if row.event.ex_date <= cutoff)
        or a.frozen_opening_orders != tuple(row for row in b.frozen_opening_orders
                                           if row.signal_date <= cutoff)
        or a.closing_opening_orders != {day: orders for day, orders in
                                       b.closing_opening_orders.items() if day <= cutoff}
        or short.marks != [mark for mark in full.marks if mark.day <= cutoff]
        or short.transfer != (full.transfer if full.transfer and full.transfer.deposited <= cutoff
                              else None)
    ):
        raise ValueError(f"later inputs changed the order or valuation prefix through {cutoff}")


def event_boundaries(
    market: Market, rates: RateTable, anchor: int, end: int, full: PriceReplay,
) -> set[int]:
    eligible = set(market.days[anchor:end + 1])
    dates = {trade.trade_date for trade in full.result.trades}
    if full.transfer:
        dates.add(full.transfer.deposited)
    for event in market.dividends:
        dates.update(day for day in (event.ex_date, event.payment_date) if day in eligible)
    for quote in rates.quotes:
        index = bisect_right(market.days, quote.effective)
        if anchor < index <= end:
            dates.add(market.days[index])
    indexes = {market.days.index(day, anchor, end + 1) for day in dates}
    return {i for point in indexes for i in (point - 1, point) if anchor <= i < end}


def summary(rows: list[Window]) -> dict:
    funded = [row.redeposit_interest for row in rows if row.deposited]
    return {
        **summarize_spreads([row.spread for row in rows]),
        "losses": sum(row.spread < 0 for row in rows),
        "ties": sum(row.spread == 0 for row in rows),
        "mean_spread": sum(row.spread for row in rows) / len(rows),
        "win_fraction": Decimal(sum(row.spread > 0 for row in rows)) / len(rows),
        "unfilled": sum(not row.bought for row in rows),
        "redeposited": len(funded),
        "win_count_without_redeposit": sum(row.spread > row.redeposit_interest for row in rows),
        "median_redeposit_interest_where_used": median(funded) if funded else None,
        "max_intraday_drawdown": max(row.max_drawdown for row in rows),
    }


def nonoverlapping(rows: list[Window], horizon: int) -> list[list[Window]]:
    period = (horizon + REVIEW_INTERVAL - 1) // REVIEW_INTERVAL * REVIEW_INTERVAL
    groups: dict[int, list[Window]] = {}
    for row in rows:
        groups.setdefault(row.offset % period, []).append(row)
    for group in groups.values():
        if any(a.through >= b.review for a, b in zip(group, group[1:], strict=False)):
            raise ValueError("an analysis chain contains overlapping market exposure")
    return list(groups.values())


def summarize(rows: list[Window], horizon: int) -> dict:
    phases = {phase: summary([row for row in rows if row.offset % REVIEW_INTERVAL == phase])
              for phase in range(REVIEW_INTERVAL)}
    groups = nonoverlapping(rows, horizon)
    wins = [sum(row.spread > 0 for row in group) for group in groups]
    stat = [summary(group) for group in groups]
    eras = {}
    for lower, upper in ERAS:
        selected = [row for row in rows if lower <= row.review.year <= upper]
        if selected:
            eras[f"{lower}-{upper}"] = summary(selected)
    years = {year: summary([row for row in rows if row.review.year == year])
             for year in sorted({row.review.year for row in rows})}
    return {
        "all_starts": summary(rows), "original_phase": phases[0], "phases": phases,
        "nonoverlapping_chains": {
            "chains": len(groups), "windows_per_chain": Counter(map(len, groups)),
            "positive_mean_chains": sum(s["mean_spread"] > 0 for s in stat),
            "strict_majority_win_chains": sum(2 * w > len(group)
                                              for w, group in zip(wins, groups, strict=True)),
            "unanimous_win_chains": sum(w == len(group)
                                        for w, group in zip(wins, groups, strict=True)),
            "no_win_chains": wins.count(0),
            "min_mean_spread": min(s["mean_spread"] for s in stat),
            "max_mean_spread": max(s["mean_spread"] for s in stat),
        },
        "entry_eras": eras, "entry_years": years,
        "latest_complete": {**asdict(rows[-1]), "spread": rows[-1].spread},
    }


def replay(market: Market, rates: RateTable) -> dict:
    start, last = LEGACY_REVIEW, len(market.days) - 1
    rows = {horizon: [] for horizon in HORIZONS}
    audited = 0
    for anchor in range(start, last - min(HORIZONS) + 1):
        lengths = tuple(h for h in HORIZONS if anchor + h <= last)
        full = windows_for_anchor(market, rates, anchor, lengths)
        cutoffs = set()
        for horizon, window in full.windows.items():
            rows[horizon].append(window)
            if horizon < max(lengths) and (anchor - start) % 97 == 0:
                cutoffs.add(anchor + horizon)
        if anchor - start in (0, 900, 1900, 2350):
            cutoffs.update(event_boundaries(market, rates, anchor, anchor + max(lengths), full))
        for end in sorted(cutoffs):
            cutoff = market.days[end]
            known = RateTable([quote for quote in rates.quotes if quote.effective < cutoff])
            shortened = windows_for_anchor(market, known, anchor, (end - anchor,))
            require_same_prefix(shortened, full, cutoff)
            fixed = full.windows.get(end - anchor)
            if fixed is not None and shortened.windows[end - anchor] != fixed:
                raise ValueError(f"later inputs changed the relative result through {cutoff}")
            audited += 1
    short, long = HORIZONS
    return {"equity_snapshot_sha256": SOURCE_SHA, "rate_snapshot_sha256": RATE_SHA256,
            "through": market.days[last], "bps": BPS, "transfer_delay": 1,
            "prefix_checks": audited,
            "horizons": {h: summarize(rows[h], h) for h in HORIZONS},
            "matched_short_horizon": summary(rows[short][:len(rows[long])])}


def main() -> None:
    with duckdb.connect("data/stock_master.duckdb", read_only=True) as connection:
        market = read_market(connection)
    print(json.dumps(replay(market, load_rates()), default=str, indent=2))


if __name__ == "__main__":
    main()
