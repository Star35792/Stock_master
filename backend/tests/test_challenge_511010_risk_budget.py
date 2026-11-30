from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

from app.backtest.engine import EquitySnapshot
from scripts.research.challenge_511010_risk_budget import (
    BOND,
    BOOKS,
    EQUITY,
    RATE_AND_DISCOUNT_LOSS,
    Inputs,
    replay_book,
    window_risk,
)


def test_rate_window_uses_prior_close_and_preserves_inherited_high_water():
    dates = [date(2022, 10, 28) + timedelta(days=offset) for offset in range(5)]
    values = map(Decimal, (100000, 110000, 105000, 100000, 102000))
    curve = [EquitySnapshot(day, equity, Decimal(0), equity)
             for day, equity in zip(dates, values, strict=True)]
    result = SimpleNamespace(initial_cash=Decimal(100000), equity_curve=curve)
    metrics = window_risk(result, dates[3], dates[4])
    assert metrics == {
        "period_return": Decimal(102000) / Decimal(105000) - 1,
        "window_drawdown": 1 - Decimal(100000) / Decimal(105000),
        "drawdown_from_inception_peak": 1 - Decimal(100000) / Decimal(110000),
    }
    assert RATE_AND_DISCOUNT_LOSS == Decimal("0.114196")


def test_bond_only_guard_freezes_and_retries_exit_without_using_next_open_prices():
    closes = tuple(map(Decimal, ("100", "100", "110", "121", "133.1", "146.41", "161.05",
                                "177.15", "194.87", "194.87", "194.87")))
    days = [date(2026, 1, 2) + timedelta(days=index) for index in range(len(closes))]
    bond_bars = [SimpleNamespace(
        trade_date=day, symbol=BOND, security_type="etf", adjust_type="none", is_suspended=False,
        open=close, close=close, limit_down=close * Decimal("0.9"), limit_up=close * Decimal("1.1"),
    ) for day, close in zip(days, closes, strict=True)]
    # The equity input is deliberately incomplete. A guarded bond-only book must not consume it.
    market = Inputs(days, {BOND: bond_bars, EQUITY: []}, [], 0, "isolated")
    book = BOOKS["bond_20_cash_floor"]
    prefix = replay_book(market, 0, 9, book, 15, 1)
    [event] = prefix.cash_floor_exits
    assert event.trigger_date == days[8]
    [pending] = prefix.closing_opening_orders[days[9]]
    assert pending.next_execution_date == days[10]
    assert pending.order.signal_date == days[8] and pending.order.quantity_delta == -100
    full = replay_book(market, 0, 10, book, 15, 1)
    assert [item.trade_date for item in full.trades] == [days[1], days[10]]
    assert full.closing_opening_orders[days[9]] == prefix.closing_opening_orders[days[9]]
    assert full.equity_curve[:10] == prefix.equity_curve
