from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

from app.backtest.engine import CashStressBudget
from scripts.research.challenge_511010_stress_limit import (
    BOND,
    BOND_TARGET,
    GROWTH,
    Inputs,
    blocked_exit_counterexample,
    run_book,
    run_window,
)


def bond_market(prior_close: str, next_open: str) -> Inputs:
    close, opening = Decimal(prior_close), Decimal(next_open)
    days = [date(2026, 11, 20), date(2026, 11, 23)]
    bars = [SimpleNamespace(
        trade_date=day, symbol=BOND, security_type="etf", adjust_type="none", is_suspended=False,
        open=price, close=close, limit_down=close * Decimal("0.90"),
        limit_up=close * Decimal("1.10"),
    ) for day, price in zip(days, (close, opening), strict=True)]
    return Inputs(days, {BOND: bars}, [], 0, "isolated")


def test_stress_order_freezes_limit_and_lot_before_reading_the_next_open():
    accepted = bond_market("141.411", "143.689")
    rejected = bond_market("141.411", "143.690")
    prefix = run_book(accepted, 0, 0, "stress_limit", 15, 0)
    [order] = prefix.frozen_opening_orders
    assert order.quantity_delta == 100
    assert order.buy_price_ceiling == Decimal("143.905")
    assert order.reserved_cash == Decimal("14417.08575")
    high_open = run_book(rejected, 0, 1, "stress_limit", 15, 0)
    low_open = run_book(accepted, 0, 1, "stress_limit", 15, 0)
    assert low_open.frozen_opening_orders == high_open.frozen_opening_orders == (order,)
    assert len(low_open.trades) == 1 and low_open.trades[0].quantity == 100
    assert not high_open.trades
    assert high_open.execution_events[0].reason == "modeled fill exceeds frozen buy ceiling"


def test_lower_ceiling_can_preserve_a_second_lot_relative_to_the_default_limit():
    market = bond_market("140", "140")
    result = run_window(
        market, 0, 0, {BOND: Decimal("0.40")}, 15, 0, exit_cash_floor=Decimal("0.70"),
        cash_stress_growth_factor=Decimal("1.01"),
    )
    [order] = result.frozen_opening_orders
    assert order.quantity_delta == 200
    assert Decimal("140") < order.buy_price_ceiling < Decimal("154")
    assert order.reserved_cash < Decimal("30000")


def test_an_extra_up_session_can_remove_all_affordable_lots():
    market = bond_market("141.411", "141.411")
    run = run_window(
        market, 0, 0, BOND_TARGET, 15, 0, exit_cash_floor=Decimal("0.70"),
        cash_stress_growth_factor=GROWTH * Decimal("1.10"),
        next_open_after_history=market.days[-1] + timedelta(days=1),
    )
    assert run.closing_opening_orders[market.days[0]] == ()
    assert not run.trades


def test_cash_threshold_is_strict_and_keeps_receivable_out_of_available_cash():
    budget = CashStressBudget(Decimal(100), Decimal(100), Decimal(3), Decimal("0.70"), Decimal(2))
    assert not budget.fits(Decimal(30), Decimal("12"))
    assert budget.fits(Decimal("29.99"), Decimal("12"))
    assert not budget.fits(Decimal("29.99"), Decimal("14"))


def test_sell_refusal_can_break_actual_drawdown_even_after_admissible_buy():
    report = blocked_exit_counterexample(Decimal("141.411"))
    assert report["worst_approved_buy"][0] < Decimal("0.30")
    assert report["max_drawdown"] > Decimal("0.32")
    assert report["exit_trigger_count"] == 1
    assert report["rejected_sell_attempts"] == 29
