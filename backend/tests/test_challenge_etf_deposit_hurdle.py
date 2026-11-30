from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

from app.backtest.cash_dividend import ResearchCashDividend
from scripts.research.challenge_deposit_benchmark import Quote, RateTable
from scripts.research.challenge_etf_deposit_hurdle import (
    Comparison,
    EntryCheck,
    entry_checks,
    summarize,
)
from scripts.research.challenge_etf_entry_windows import Market
from scripts.research.challenge_etf_overlapping_windows import Window


def example() -> tuple[Market, RateTable]:
    left = date(2024, 1, 2)
    middle = left + timedelta(days=365)
    later = middle + timedelta(days=1)
    days = [left, middle, later]
    bars = [SimpleNamespace(trade_date=d, close=Decimal(100)) for d in days]
    payouts = [ResearchCashDividend("510300.SH", day - timedelta(days=1), day,
                                    day + timedelta(days=3), Decimal(value))
               for day, value in zip(days, ("3", "2", "5"), strict=True)]
    table = RateTable([
        Quote(left, Decimal("0.05"), Decimal(1), Decimal(2)),
        Quote(middle, Decimal("0.05"), Decimal(1), Decimal(4)),
    ])
    return Market(days, bars, payouts), table


def test_start_ex_dividend_does_not_count_and_a_tie_does_not_enter():
    market, rates = example()
    result = entry_checks(market, rates, lookback=1)

    assert result[0].rate_at_review_pct is None and not result[0].eligible
    assert result[1].trailing_return == result[1].holding_period_hurdle == Decimal("0.02")
    assert result[1].rate_at_review_pct == Decimal(2)
    assert not result[1].eligible


def test_later_dividend_rate_and_prices_are_irrelevant_at_an_already_observed_close():
    market, rates = example()
    market.bars[1].close += Decimal("0.01")
    full = entry_checks(market, rates, lookback=1)
    prefix = Market(market.days[:2], market.bars[:2], market.dividends[:2])

    assert full[1].eligible
    assert entry_checks(prefix, RateTable([rates.quotes[0]]), lookback=1) == full[:2]


def test_no_entry_turns_an_original_gain_or_loss_into_a_deposit_tie():
    review = date(2025, 1, 2)
    bank = Decimal(100000)
    disabled = EntryCheck(review, None, None, None, None, False)
    rows = []
    for excess in (-200, 300):
        original = Window(0, review, review + timedelta(days=400), bank + excess, bank, Decimal(0),
                          Decimal("0.015"), True, False)
        rows.append(Comparison(original, disabled, Decimal(0)))
    stats = summarize(rows)

    assert stats["windows"] == stats["gated"]["ties"] == 2
    assert stats["gated"]["beat_deposit"] == stats["gated"]["losses"] == 0
    assert stats["sum_avoided_losses"] == Decimal(200)
    assert stats["sum_forgone_gains"] == Decimal(300)
    assert stats["skipped_decisions"]["insufficient_history"]["original_wins"] == 1
    assert stats["skipped_decisions"]["below_hurdle"]["windows"] == 0
