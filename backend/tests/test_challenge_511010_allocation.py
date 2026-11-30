from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

from scripts.research.challenge_511010_allocation import (
    BOND,
    EQUITY,
    Inputs,
    book_summary,
    run_window,
)


def fixture_market():
    days = [date(2026, 10, 10) + timedelta(days=offset) for offset in range(3)]
    bars = {
        symbol: [SimpleNamespace(
            trade_date=day, symbol=symbol, security_type="etf", adjust_type="none",
            open=price, close=price, is_suspended=False,
            limit_down=price * Decimal("0.9"), limit_up=price * Decimal("1.1"),
        ) for day in days]
        for symbol, price in ((EQUITY, Decimal("4.018")), (BOND, Decimal("141.411")))
    }
    return Inputs(days, bars, [], 0, "mock")


def test_bond_round_lot_constrains_positions_before_any_next_open():
    market = fixture_market()
    prefix = run_window(market, 0, 0, "equity_10_bond_40", 15, 0)
    assert len(prefix.equity_curve) == 1
    assert not prefix.trades
    assert {order.symbol: order.quantity_delta for order in prefix.frozen_opening_orders} == {
        EQUITY: 2400, BOND: 200,
    }
    extended = run_window(market, 0, 1, "equity_10_bond_40", 15, 0)
    assert prefix.frozen_opening_orders == extended.frozen_opening_orders
    assert {trade.symbol: trade.quantity for trade in extended.trades} == {EQUITY: 2400, BOND: 200}


def test_joint_total_loss_stress_includes_pending_bond_and_stock_buys():
    market = fixture_market()
    result = run_window(market, 0, 1, "equity_10_bond_40", 15, 0)
    closes = {(bar.trade_date, bar.symbol): bar.close for rows in market.bars.values()
              for bar in rows}
    amount, day, path = book_summary(result, closes)["stresses"]["both_zero"]
    assert amount > Decimal("0.40")
    assert day == market.days[0]
    assert path == "pending_buys_filled"
