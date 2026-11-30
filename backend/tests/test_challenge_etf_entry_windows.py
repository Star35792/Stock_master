from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

from app.backtest.cash_dividend import ResearchCashDividend
from scripts.research.challenge_etf_entry_windows import (
    INITIAL_CASH,
    SYMBOL,
    Market,
    measure,
    run_window,
    summarize,
    with_etf_limits,
)


def market_fixture(prices, *, with_dividend=False):
    days = [date(2020, 1, 1) + timedelta(days=i) for i in range(len(prices))]
    dividends = []
    if with_dividend:
        dividends.append(
            ResearchCashDividend(SYMBOL, days[1], days[2], days[4], Decimal("0.10")),
        )
    bars = []
    for day, (open_text, close_text) in zip(days, prices, strict=True):
        opening, close = Decimal(open_text), Decimal(close_text)
        bars.append(SimpleNamespace(
            trade_date=day, symbol=SYMBOL, security_type="etf", adjust_type="none",
            is_suspended=False, open=opening, close=close,
            low=min(opening, close), high=max(opening, close), limit_down=None, limit_up=None,
        ))
    cash_by_ex_date = {item.ex_date: item.cash_per_share for item in dividends}
    return Market(days, with_etf_limits(bars, cash_by_ex_date), dividends)


def test_passive_first_open_rejection_is_retained_as_a_cash_window():
    market = market_fixture([("4", "4"), ("4", "4"), ("4.4", "4"), ("4", "4.1")])
    rejected = run_window(market, 1, 3, "hold_10", 15, 0)
    assert len(rejected.execution_events) == 1
    assert rejected.execution_events[0].trade_date == market.days[2]
    assert not rejected.trades
    outcome = measure(rejected, 2)
    assert outcome.review == market.days[1]
    assert outcome.through == market.days[3]
    assert outcome.net_return == outcome.max_drawdown == 0
    assert summarize([outcome], [outcome])["no_trade"] == 1


def test_window_does_not_credit_past_holdings_or_force_end_liquidation():
    market = market_fixture(
        [("4", "4"), ("4", "4"), ("3.9", "3.9"), ("3.9", "3.9"), ("3.9", "3.9")],
        with_dividend=True,
    )
    older = run_window(market, 0, 3, "hold_10", 15, 0)
    fresh = run_window(market, 2, 3, "fixed_10", 15, 0)
    cash = run_window(market, 2, 3, "cash", 15, 0)
    assert [trade.side for trade in older.trades] == ["buy"]
    assert older.equity_curve[-1].dividend_receivable == Decimal(250)
    assert fresh.equity_curve[-1].dividend_receivable == 0
    assert older.equity_curve[-1].market_value > 0
    assert measure(older, 1).trades == 1
    assert cash.equity_curve[-1].total_equity == INITIAL_CASH


def test_last_close_can_freeze_next_open_without_a_future_valuation_or_fill():
    market = market_fixture([("4", "4"), ("4", "4")])
    next_open = market.days[-1] + timedelta(days=1)
    result = run_window(market, 1, 1, "fixed_10", 15, 0, next_open_after_history=next_open)
    assert [point.trade_date for point in result.equity_curve] == [market.days[-1]]
    assert not result.trades
    [pending] = result.closing_opening_orders[market.days[-1]]
    assert pending.next_execution_date == next_open
    assert pending.order.reserved_cash > 0
