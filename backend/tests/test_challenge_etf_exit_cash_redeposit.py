from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.backtest.engine import BacktestResult, BacktestTrade, EquitySnapshot
from scripts.research.challenge_deposit_benchmark import Quote, RateTable
from scripts.research.challenge_etf_exit_cash_redeposit import (
    add_interest,
    assert_funding_prefix,
    deposit_after_exit,
)
from scripts.research.challenge_etf_intraday_exit import Mark


def exit_fixture() -> tuple[BacktestResult, RateTable, list[date]]:
    start = date(2025, 1, 2)
    days = [start + timedelta(days=i) for i in range(9)] + [date(2026, 1, 5)]
    cash = [Decimal(v) for v in ("10000", "0", "10000.009", *(["10120.009"] * 7))]
    values = [Decimal(0), Decimal(10000), *([Decimal(0)] * 8)]
    receivables = [Decimal(0), Decimal(0), Decimal(120), *([Decimal(0)] * 7)]
    curve = [EquitySnapshot(day, balance, value, balance + value + recv, recv)
             for day, balance, value, recv in zip(days, cash, values, receivables, strict=True)]
    trades = [BacktestTrade(days[0], days[1], "510300.SH", "buy", 100, Decimal(100),
                            Decimal(100), Decimal(0), Decimal(0)),
              BacktestTrade(days[1], days[2], "510300.SH", "sell", 100, Decimal("100.00009"),
                            Decimal("100.00009"), Decimal(0), cash[2])]
    result = BacktestResult(cash[0], cash[-1], Decimal(0), trades, [], curve)
    rates = RateTable([
        Quote(date(2024, 12, 1), Decimal("0.05"), Decimal("1"), Decimal("2")),
        Quote(days[3], Decimal("0.05"), Decimal("1"), Decimal("5")),
    ])
    return result, rates, days


def test_transfer_uses_only_cash_before_the_open_and_adds_no_extra_principal():
    result, rates, days = exit_fixture()
    quick, gains = deposit_after_exit(result, rates, 1)
    slow, _ = deposit_after_exit(result, rates, 5)

    assert quick is not None and slow is not None
    assert quick.cash_sampled_at_close == days[2] and quick.deposited == days[3]
    assert quick.principal == Decimal("10000.00") and quick.excluded_receivable == Decimal(120)
    assert quick.opening_rate_pct == Decimal(2) and slow.opening_rate_pct == Decimal(5)
    assert slow.principal == Decimal("10120.00") and slow.excluded_receivable == 0
    marks = [Mark(point.trade_date, "close", point.total_equity) for point in result.equity_curve]
    adjusted = add_interest(marks, gains)
    assert adjusted[:4] == marks[:4]
    assert adjusted[-1].equity - marks[-1].equity == Decimal(200)


def test_funding_is_causal_and_requires_the_transfer_day_to_be_observed():
    result, rates, days = exit_fixture()
    for end in days:
        assert_funding_prefix(result, rates, end, delay=1)
        assert_funding_prefix(result, rates, end, delay=5)
    unfilled = replace(result, trades=result.trades[:1])
    assert deposit_after_exit(unfilled, rates, 1) == (None, {})
    assert deposit_after_exit(result, rates, 20) == (None, {})


def test_partial_sale_cannot_fund_a_permanent_post_exit_deposit():
    result, rates, _ = exit_fixture()
    partial = replace(result, trades=[result.trades[0], replace(result.trades[-1], quantity=50)])

    with pytest.raises(ValueError, match="single final, complete sale"):
        deposit_after_exit(partial, rates, 1)
