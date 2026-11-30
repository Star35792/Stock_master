from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from scripts.research.challenge_deposit_benchmark import deposit_metrics, load_rates
from scripts.research.challenge_deposit_equity_sleeve import (
    DEPOSIT_PRINCIPAL,
    INITIAL_CASH,
    SYMBOL,
    TRADING_CASH,
    Market,
    bank_values,
    bounded_price_path_counterexample,
    hybrid_values,
    run_sleeve,
)


def market_fixture():
    days = [date(2025, 1, 6), date(2025, 1, 7), date(2025, 1, 8)]
    price = Decimal("4.018")
    bars = [SimpleNamespace(
        trade_date=day, symbol=SYMBOL, security_type="etf", adjust_type="none",
        open=price, close=price, is_suspended=False,
        limit_up=Decimal("4.419"), limit_down=Decimal("3.617"),
    ) for day in days]
    return Market(days, bars, [])


def test_open_order_is_frozen_before_future_price_and_refused_buy_is_not_retried():
    market = market_fixture()
    prefix = run_sleeve(market, 0, 0, book="up_to_10000", bps=15)
    market.bars[1].open = market.bars[1].limit_up
    later = run_sleeve(market, 0, 2, book="up_to_10000", bps=15)

    assert prefix.frozen_opening_orders == later.frozen_opening_orders
    assert prefix.frozen_opening_orders[0].quantity_delta == 2200
    assert prefix.frozen_opening_orders[0].reserved_cash <= TRADING_CASH
    assert len(later.execution_events) == 1
    assert later.trades == []


def test_combined_curve_starts_at_100000_and_drawdown_uses_a_common_peak():
    market = market_fixture()
    assert bank_values(market.days, load_rates())[:2] == [DEPOSIT_PRINCIPAL, DEPOSIT_PRINCIPAL]
    result = SimpleNamespace(initial_cash=TRADING_CASH, equity_curve=[
        SimpleNamespace(trade_date=day, total_equity=Decimal(amount))
        for day, amount in zip(market.days, (10000, 20000, 12000), strict=True)
    ])
    curve = hybrid_values(result, market.days, list(map(Decimal, (90000, 91000, 92000))))

    assert curve == [INITIAL_CASH, Decimal(111000), Decimal(104000)]
    assert deposit_metrics(curve)["max_drawdown"] == 1 - Decimal(104) / 111


def test_bounded_positive_price_path_can_breach_thirty_percent():
    counterexample = bounded_price_path_counterexample()

    assert counterexample["terminal_etf_close"] == Decimal("2.718")
    assert counterexample["max_drawdown"] > Decimal("0.30")
