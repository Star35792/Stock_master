from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.backtest.engine import EquitySnapshot, TargetWeightSignal
from scripts.ingest.collect_510300_early_market import exchange_days
from scripts.research.challenge_etf_trend import (
    EARLY_PHASE,
    REVIEW_INTERVAL,
    STOCK_WEIGHT,
    SYMBOL,
    WINDOW,
    SellDelayStress,
    shock_drawdown,
    trend_signals,
    with_etf_limits,
)


def test_trend_scheduled_prefix_does_not_depend_on_future_bars_or_dividends() -> None:
    start = date(2020, 1, 1)
    bars = [
        SimpleNamespace(trade_date=start + timedelta(days=i), close=Decimal(200 + i) / 100)
        for i in range(WINDOW + 80)
    ]
    prefix = bars[:WINDOW + 39]
    expected = trend_signals(prefix, {})
    assert len(expected) == 2
    assert expected[0].signal_date == bars[WINDOW - 1].trade_date
    assert all(signal.target_weight == STOCK_WEIGHT for signal in expected)
    suffix = bars[len(prefix):]
    for bar in suffix:
        bar.close = Decimal(1)
    result = trend_signals(prefix + suffix, {suffix[0].trade_date: Decimal("0.15")})
    assert result[:len(expected)] == expected
    assert len(result) > len(expected)
    shifted = trend_signals(prefix, {}, phase=5)
    assert [signal.signal_date for signal in shifted] == [
        bars[WINDOW + offset].trade_date for offset in (4, 24)
    ]


def test_known_dividend_preserves_uptrend_hidden_by_ex_date_price_drop() -> None:
    start = date(2026, 1, 1)
    bars = [
        SimpleNamespace(trade_date=start + timedelta(days=i), close=Decimal("4.000"))
        for i in range(WINDOW)
    ]
    bars[-1].close = Decimal("3.880")
    assert trend_signals(bars, {})[0].target_weight == 0
    result = trend_signals(bars, {bars[-1].trade_date: Decimal("0.125")})
    assert result[0].target_weight == STOCK_WEIGHT


def test_etf_limit_rounds_each_side_at_three_decimals_and_rejects_conflicts() -> None:
    dates = [date(2026, 1, n) for n in (15, 16, 19)]
    bars = [
        SimpleNamespace(trade_date=day, open=close, high=close, low=close, close=close,
                        limit_up=None, limit_down=None)
        for day, close in zip(dates, map(Decimal, ("4.005", "4.005", "3.882")), strict=True)
    ]
    result = with_etf_limits(bars, {dates[2]: Decimal("0.123")})
    assert (result[1].limit_down, result[1].limit_up) == (Decimal("3.605"), Decimal("4.406"))
    assert (result[2].limit_down, result[2].limit_up) == (Decimal("3.494"), Decimal("4.270"))
    bars[2].limit_down = Decimal("3.600")
    with pytest.raises(ValueError, match="stored ETF limits conflict"):
        with_etf_limits(bars, {dates[2]: Decimal("0.123")})


def test_sell_delay_does_not_block_buys_or_extend_past_the_scheduled_opens() -> None:
    start = date(2026, 11, 16)
    sessions = [start + timedelta(days=offset) for offset in range(5)]
    policy = SellDelayStress(sessions, [TargetWeightSignal(start, SYMBOL, Decimal(0))], 3)
    checks = [policy.check(SimpleNamespace(trade_date=session)) for session in sessions]
    assert all(check.can_buy for check in checks)
    assert [check.can_sell for check in checks] == [True, False, False, False, True]


def test_shock_drawdown_keeps_historical_peak_cash_and_receivable() -> None:
    start, end = date(2026, 11, 16), date(2026, 11, 17)
    curve = [
        EquitySnapshot(start, Decimal(120000), Decimal(0), Decimal(120000)),
        EquitySnapshot(end, Decimal(68000), Decimal(30000), Decimal(100000), Decimal(2000)),
    ]
    # A 19% loss on 30,000 leaves 94,300 against the historical 120,000 peak.
    assert shock_drawdown(curve, 2) == {
        "anchor_date": end, "maximum_drawdown": Decimal(94300) / Decimal(120000) - 1,
    }
    assert shock_drawdown(curve, None) == {
        "anchor_date": end, "maximum_drawdown": Decimal(70000) / Decimal(120000) - 1,
    }


def test_early_calendar_keeps_partial_sessions_and_aligns_the_frozen_review_grid() -> None:
    sessions = exchange_days()
    assert len(sessions) == 1013
    assert {date(2016, 1, 4), date(2016, 1, 7)} <= set(sessions)
    assert sessions[WINDOW - 1 + EARLY_PHASE] == date(2013, 4, 11)
    assert (len(sessions) - EARLY_PHASE) % REVIEW_INTERVAL == 0
