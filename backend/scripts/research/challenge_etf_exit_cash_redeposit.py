"""Compare zero-interest cash with a deposit opened only after a complete ETF exit."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, replace
from datetime import date
from decimal import ROUND_DOWN, Decimal
from statistics import median
from types import SimpleNamespace

import duckdb

from app.backtest.engine import BacktestResult, EquitySnapshot
from scripts.research.challenge_deposit_benchmark import (
    CENT,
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
from scripts.research.challenge_etf_intraday_exit import Mark, drawdown, observed_paths

TRANSFER_DELAYS = (1, 5)
EXECUTION_CASES = ((15, 0), (50, 30))


@dataclass(frozen=True)
class Transfer:
    sold: date
    cash_sampled_at_close: date
    deposited: date
    principal: Decimal
    excluded_receivable: Decimal
    opening_rate_pct: Decimal


def transfer_terms(
    sold: date, available: EquitySnapshot, funded: date, rates: RateTable,
) -> Transfer | None:
    principal = available.cash.quantize(CENT, rounding=ROUND_DOWN)
    if principal <= 0:
        return None
    return Transfer(sold, available.trade_date, funded, principal,
                    available.dividend_receivable, rates.as_of(funded).one_year_pct)


def deposit_after_exit(
    result: BacktestResult, rates: RateTable, delay: int,
) -> tuple[Transfer | None, dict[date, Decimal]]:
    """Move only prior-close cash on a later observed session, returning the interest increment."""
    if delay < 1:
        raise ValueError("cash must stay in the trading book until at least the next session")
    sells = [trade for trade in result.trades if trade.side == "sell"]
    if not sells:
        return None, {}
    bought = sum(trade.quantity for trade in result.trades if trade.side == "buy")
    if len(sells) != 1 or result.trades[-1] != sells[0] or sells[0].quantity != bought:
        raise ValueError("the redeposit rule requires a single final, complete sale")

    curve = result.equity_curve
    days = [point.trade_date for point in curve]
    sale_day = sells[0].trade_date
    sale_index = days.index(sale_day)
    if any(point.market_value for point in curve[sale_index:]):
        raise ValueError("open ETF positions cannot fund the post-exit deposit")
    funding_index = sale_index + delay
    if funding_index >= len(days):
        return None, {}
    funded = days[funding_index]
    transfer = transfer_terms(sale_day, curve[funding_index - 1], funded, rates)
    if transfer is None:
        return None, {}
    principal = transfer.principal
    deposits = redeemable_curve(days[funding_index - 1:], rates, 12, starting_cash=principal)
    uplift = {day: value - principal for day, value in
              zip(days[funding_index:], deposits[1:], strict=True)}
    if uplift[funded] != 0:
        raise ValueError("moving the principal must not change the opening book value")
    return transfer, uplift


def add_interest(marks: list[Mark], by_day: dict[date, Decimal]) -> list[Mark]:
    return [replace(mark, equity=mark.equity + by_day.get(mark.day, Decimal(0))) for mark in marks]


def evaluate(
    result: BacktestResult, bars: list[SimpleNamespace], bank: list[Decimal],
    vested: list[Decimal], rates: RateTable, benchmark: Decimal,
) -> dict:
    closes, _, marks = observed_paths(result, bars, bank)
    cash_terminal = closes[-1].equity
    cash_risk = drawdown(marks).value
    days = [bar.trade_date for bar in bars]
    transfers = {}
    for delay in TRANSFER_DELAYS:
        transfer, uplift = deposit_after_exit(result, rates, delay)
        after = add_interest(marks, uplift)
        terminal = cash_terminal + uplift.get(closes[-1].day, Decimal(0))
        excess = terminal - benchmark
        combined_early_interest = None
        if transfer is not None:
            i = days.index(transfer.deposited)
            vested_side = redeemable_curve(days[i - 1:], rates, 12,
                                           starting_cash=transfer.principal,
                                           include_early_interest=False)
            combined_early_interest = max(
                early - settled + uplift[day] + transfer.principal - additional_principal
                for day, early, settled, additional_principal in
                zip(days[i:], bank[i:], vested[i:], vested_side[1:], strict=True)
            )
        transfers[delay] = {
            "terminal": terminal, "net_uplift": terminal - cash_terminal,
            "spread_over_full_deposit": excess, "intraday_drawdown": drawdown(after).value,
            "transfer": asdict(transfer) if transfer else None,
            "max_combined_early_interest": combined_early_interest,
        }
    return {"all_deposit_terminal": benchmark, "zero_interest_cash_terminal": cash_terminal,
            "zero_interest_spread": cash_terminal - benchmark,
            "zero_interest_drawdown": cash_risk, "transfers": transfers}


def assert_funding_prefix(
    result: BacktestResult, rates: RateTable, end: date, *, delay: int,
) -> None:
    approved = RateTable([quote for quote in rates.quotes if quote.effective < end])
    short = replace(result, equity_curve=[point for point in result.equity_curve
                                          if point.trade_date <= end],
                    trades=[trade for trade in result.trades if trade.trade_date <= end])
    transfer, uplift = deposit_after_exit(result, rates, delay)
    expected_transfer = transfer if transfer and transfer.deposited <= end else None
    expected = {d: value for d, value in uplift.items() if d <= end}
    actual_transfer, actual = deposit_after_exit(short, approved, delay)
    if actual_transfer != expected_transfer or actual != expected:
        raise ValueError(f"a later sale, payment or quote changed the deposit through {end}")


def summarize_rolling(rows: list[dict]) -> dict:
    transfers = {}
    for delay in TRANSFER_DELAYS:
        scenarios = [row["transfers"][delay] for row in rows]
        funded = [row for row in scenarios if row["transfer"] is not None]
        transfers[delay] = {
            **summarize_spreads([row["spread_over_full_deposit"] for row in scenarios]),
            "funded": len(funded),
            "positive_uplift": sum(row["net_uplift"] > 0 for row in funded),
            "median_uplift_when_funded": median([row["net_uplift"] for row in funded])
            if funded else None,
            "max_intraday_drawdown": max(row["intraday_drawdown"] for row in scenarios),
            "max_combined_early_interest": max((
                row["max_combined_early_interest"] for row in funded
            ), default=None),
        }
    return {
        "cash_spreads": summarize_spreads([row["zero_interest_spread"] for row in rows]),
        "transfers": transfers,
    }


def replay(market: Market, rates: RateTable) -> dict:
    start, last = LEGACY_REVIEW, len(market.days) - 1
    continuous, rolling = {}, {}
    checked = 0
    for bps, exit_delay in EXECUTION_CASES:
        label = f"{bps}bp_delay{exit_delay}"
        days = market.days[start:]
        bank, vested = bank_bases(days, rates)
        final, _ = run_candidate(market, start, last, bps, bank, vested, sell_delay=exit_delay,
                                  dividend_aware=True)
        continuous[label] = evaluate(final, market.bars[start:], bank, vested, rates,
                                     redeemable_curve(days, rates, 12)[-1])
        for wait in TRANSFER_DELAYS:
            transfer, _ = deposit_after_exit(final, rates, wait)
            if transfer is None:
                continue
            index = days.index(transfer.deposited)
            samples = {days[index - 1], transfer.deposited, days[-1]}
            samples.update(days[index + 240::240])
            for cutoff in sorted(samples):
                assert_funding_prefix(final, rates, cutoff, delay=wait)
                checked += 1
        rolling[label] = {}
        for horizon in HORIZONS:
            records = []
            for anchor in range(start, last - horizon + 1, REVIEW_INTERVAL):
                end = anchor + horizon
                dates = market.days[anchor:end + 1]
                bank, vested = bank_bases(dates, rates)
                candidate, _ = run_candidate(market, anchor, end, bps, bank, vested,
                                             sell_delay=exit_delay, dividend_aware=True)
                records.append(evaluate(candidate, market.bars[anchor:end + 1], bank, vested, rates,
                                        redeemable_curve(dates, rates, 12)[-1]))
            rolling[label][horizon] = summarize_rolling(records)
    return {"equity_snapshot_sha256": SOURCE_SHA, "rate_snapshot_sha256": RATE_SHA256,
            "start": market.days[start], "through": market.days[last], "continuous": continuous,
            "rolling": rolling, "funding_prefix_checks": checked}


def main() -> None:
    with duckdb.connect("data/stock_master.duckdb", read_only=True) as connection:
        market = read_market(connection)
    print(json.dumps(replay(market, load_rates()), default=str, indent=2))


if __name__ == "__main__":
    main()
