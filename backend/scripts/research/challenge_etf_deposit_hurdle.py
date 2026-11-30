"""Test a causal, one-time ETF entry hurdle against the available deposit quote."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
from statistics import median

import duckdb

from scripts.research.challenge_deposit_benchmark import (
    RATE_SHA256,
    RateTable,
    deposit_metrics,
    load_rates,
    redeemable_curve,
    summarize_spreads,
)
from scripts.research.challenge_etf_entry_windows import (
    HORIZONS,
    LEGACY_REVIEW,
    REVIEW_INTERVAL,
    SOURCE_SHA,
    Market,
    read_market,
)
from scripts.research.challenge_etf_overlapping_windows import (
    BPS,
    ERAS,
    Window,
    windows_for_anchor,
)

LOOKBACK = 252


@dataclass(frozen=True)
class EntryCheck:
    review: date
    preceding_close: date | None
    trailing_return: Decimal | None
    rate_at_review_pct: Decimal | None
    holding_period_hurdle: Decimal | None
    eligible: bool


def entry_checks(market: Market, rates: RateTable, lookback: int = LOOKBACK) -> list[EntryCheck]:
    if lookback < 1:
        raise ValueError("the ETF hurdle needs a positive lookback")
    dividends = {item.ex_date: item.cash_per_share for item in market.dividends}
    cumulative, checks = [], []
    cash_per_share = Decimal(0)
    for i, (day, bar) in enumerate(zip(market.days, market.bars, strict=True)):
        if day != bar.trade_date or bar.close <= 0:
            raise ValueError("the ETF hurdle needs a positive trusted close on every session")
        cash_per_share += dividends.get(day, Decimal(0))
        cumulative.append(cash_per_share)
        if i < lookback:
            checks.append(EntryCheck(day, None, None, None, None, False))
            continue
        rate = rates.as_of(day).one_year_pct
        j = i - lookback
        prior_day, prior_close = market.days[j], market.bars[j].close
        holding_days = (day - prior_day).days
        gain = bar.close - prior_close + cumulative[i] - cumulative[j]
        growth = gain / prior_close
        hurdle = rate * holding_days / 36500
        eligible = gain * 36500 > prior_close * rate * holding_days
        checks.append(EntryCheck(day, prior_day, growth, rate, hurdle, eligible))
    return checks


@dataclass(frozen=True)
class Comparison:
    original: Window
    entry: EntryCheck
    gated_drawdown: Decimal

    @property
    def gated_spread(self) -> Decimal:
        return self.original.spread if self.entry.eligible else Decimal(0)

    @property
    def added_value(self) -> Decimal:
        return self.gated_spread - self.original.spread


def summarize(rows: list[Comparison]) -> dict:
    allowed = [row for row in rows if row.entry.eligible]
    missing = [row.original.spread for row in rows if row.entry.preceding_close is None]
    rejected = [row.original.spread for row in rows
                if row.entry.preceding_close is not None and not row.entry.eligible]
    return {
        "windows": len(rows), "allowed": len(allowed),
        "actually_bought": sum(row.original.bought for row in allowed),
        "insufficient_history": len(missing),
        "skipped_decisions": {label: {
            "windows": len(spreads), "original_wins": sum(v > 0 for v in spreads),
            "original_losses": sum(v < 0 for v in spreads),
            "original_ties": sum(v == 0 for v in spreads),
            "sum_forgone_gains": sum((v for v in spreads if v > 0), Decimal(0)),
            "sum_avoided_losses": -sum((v for v in spreads if v < 0), Decimal(0)),
        } for label, spreads in (("insufficient_history", missing), ("below_hurdle", rejected))},
        "original": summarize_spreads([row.original.spread for row in rows]),
        "gated": {**summarize_spreads([row.gated_spread for row in rows]),
                  "losses": sum(row.gated_spread < 0 for row in rows),
                  "ties": sum(row.gated_spread == 0 for row in rows),
                  "max_drawdown": max(row.gated_drawdown for row in rows)},
        "mean_original_spread": sum(row.original.spread for row in rows) / len(rows),
        "mean_gated_spread": sum(row.gated_spread for row in rows) / len(rows),
        "blunted_original_losses": sum(row.added_value > 0 for row in rows),
        "forgone_original_wins": sum(row.added_value < 0 for row in rows),
        "sum_avoided_losses": sum((row.added_value for row in rows if row.added_value > 0),
                                  Decimal(0)),
        "sum_forgone_gains": -sum((row.added_value for row in rows if row.added_value < 0),
                                   Decimal(0)),
        "median_spread_if_allowed": median(row.original.spread for row in allowed)
        if allowed else None,
    }


def audit_entry_prefix(market: Market, rates: RateTable, checks: list[EntryCheck]) -> int:
    indexes = {0, LOOKBACK - 1, LOOKBACK, *range(LOOKBACK + 30, len(market.days), 87)}
    cutoff_indexes = [i for i in sorted(indexes) if i < len(market.days) - 1
                      and market.days[i] > rates.dates[0]]
    for i in cutoff_indexes:
        cutoff = market.days[i]
        prefix = Market(market.days[:i + 1], market.bars[:i + 1],
                        [item for item in market.dividends if item.ex_date <= cutoff])
        known = RateTable([quote for quote in rates.quotes if quote.effective < cutoff])
        if entry_checks(prefix, known)[-1] != checks[i]:
            raise ValueError(f"later prices, dividends or rates changed the entry on {cutoff}")
    return len(cutoff_indexes)


def replay(market: Market, rates: RateTable) -> dict:
    checks = entry_checks(market, rates)
    audited = audit_entry_prefix(market, rates, checks)
    start, end = LEGACY_REVIEW, len(market.days) - 1
    rows = {horizon: [] for horizon in HORIZONS}
    for anchor in range(start, end - min(HORIZONS) + 1):
        horizons = tuple(h for h in HORIZONS if anchor + h <= end)
        baseline = windows_for_anchor(market, rates, anchor, horizons)
        entry = checks[anchor]
        bank = [] if entry.eligible else redeemable_curve(
            market.days[anchor:anchor + max(horizons) + 1], rates, 12,
        )
        for h, row in baseline.windows.items():
            risk = (row.max_drawdown if entry.eligible
                    else deposit_metrics(bank[:h + 1])["max_drawdown"])
            rows[h].append(Comparison(row, entry, risk))
    results = {}
    for horizon, matches in rows.items():
        eras = {}
        for start_year, end_year in ERAS:
            selected = [row for row in matches if start_year <= row.entry.review.year <= end_year]
            if selected:
                eras[f"{start_year}-{end_year}"] = summarize(selected)
        phases = {phase: summarize([row for row in matches
                                   if row.original.offset % REVIEW_INTERVAL == phase])
                  for phase in range(REVIEW_INTERVAL)}
        results[horizon] = {"all_starts": summarize(matches), "entry_eras": eras, "phases": phases}
    return {
        "start": market.days[start], "through": market.days[end], "lookback": LOOKBACK,
        "slippage_bps": BPS, "equity_snapshot_sha256": SOURCE_SHA,
        "rate_snapshot_sha256": RATE_SHA256, "entry_prefix_checks": audited,
        "latest_review": asdict(checks[-1]),
        "results": results,
    }


def main() -> None:
    with duckdb.connect("data/stock_master.duckdb", read_only=True) as connection:
        market = read_market(connection)
    print(json.dumps(replay(market, load_rates()), default=str, indent=2))


if __name__ == "__main__":
    main()
