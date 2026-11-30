from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

from app.backtest.engine import BacktestTrade, EquitySnapshot
from scripts.research.challenge_etf_exit_liquidity import HeldState, fresh_witness
from scripts.research.challenge_etf_intraday_exit import (
    SYMBOL,
    audit_paths,
    fresh_sale_witness,
    observed_paths,
    sale_drawdown_ceiling,
)


def test_opening_fill_reconciles_cash_and_ignores_the_sale_day_extremes():
    start = date(2025, 1, 6)
    buy = start + timedelta(days=1)
    sell = start + timedelta(days=2)
    prices = ((10, 10, 10, 10), (10, 12, 8, 11), (9, 50, 1, 15))
    bars = [SimpleNamespace(trade_date=day, open=Decimal(o), high=Decimal(h),
                            low=Decimal(lo), close=Decimal(c))
            for day, (o, h, lo, c) in zip((start, buy, sell), prices, strict=True)]
    trades = [BacktestTrade(start, buy, SYMBOL, "buy", 100, Decimal(10), Decimal("10.10"),
                            Decimal(5), Decimal(8985)),
              BacktestTrade(buy, sell, SYMBOL, "sell", 100, Decimal(9), Decimal("8.98"),
                            Decimal(5), Decimal(9878))]
    # A ¥20 dividend is recognized by the sell open and paid at the close.
    curve = [EquitySnapshot(start, Decimal(10000), Decimal(0), Decimal(10000)),
             EquitySnapshot(buy, Decimal(8985), Decimal(1100), Decimal(10085)),
             EquitySnapshot(sell, Decimal(9898), Decimal(0), Decimal(9898))]
    paths = observed_paths(SimpleNamespace(trades=trades, equity_curve=curve), bars,
                           [Decimal(90000)] * 3)

    assert [(mark.event, mark.equity) for mark in paths[2] if mark.day == sell] == [
        ("before_open_fill", Decimal(99905)), ("after_open_fill", Decimal(99898)),
        ("close", Decimal(99898)),
    ]
    ranges = audit_paths(paths)
    assert ranges["low_before_high"].value < ranges["high_before_low"].value
    assert ranges["high_before_low"].value == 1 - Decimal(99785) / Decimal(100185)


def test_intraday_peak_and_eventual_sale_shorten_the_minimum_refusal_path():
    price = Decimal("4.018")
    reference = fresh_witness(price)
    state = HeldState(**reference["trigger_state"])
    witness = fresh_sale_witness(price, reference)

    assert witness["lower_bound"] == witness["verified_refused_opens"] == 29
    assert witness["intraday_peak_after_refused_open"] == 21
    assert sale_drawdown_ceiling(state, 28, 15) < Decimal("0.30")
    assert Decimal("0.30") < witness["drawdown"]["value"] <= sale_drawdown_ceiling(state, 29, 15)
    assert witness["first_breach"]["event"] == "before_open_fill"
    assert witness["drawdown"]["trough"]["event"] == "after_open_fill"
