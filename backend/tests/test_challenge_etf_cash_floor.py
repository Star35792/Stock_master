from datetime import date
from decimal import Decimal

from app.backtest.engine import EquitySnapshot
from scripts.research.challenge_etf_cash_floor import (
    RETAINED_FRACTION,
    UP_STEP,
    cash_only_drawdown,
    retained_fraction_for_rise,
)


def test_cash_stress_counts_unpaid_dividends_in_peak_but_not_available_cash() -> None:
    day = date(2026, 11, 20)
    curve = [
        EquitySnapshot(day, Decimal(75000), Decimal(45000), Decimal(125000), Decimal(5000)),
    ]
    assert cash_only_drawdown(curve, rise_sessions=0) == (Decimal("0.40"), day, 1)
    assert cash_only_drawdown(curve, rise_sessions=0, reserved_cash={day: Decimal(1250)}) == (
        Decimal("0.41"), day, 1,
    )
    hypothetical_peak = Decimal(80000) + Decimal(45000) * UP_STEP ** 4
    assert cash_only_drawdown(curve, rise_sessions=4) == (
        Decimal(1) - Decimal(75000) / hypothetical_peak, day, 1,
    )


def test_four_day_cash_buffer_is_derived_from_the_future_peak() -> None:
    initial_retained = retained_fraction_for_rise(4)
    upper_peak = initial_retained + (Decimal(1) - initial_retained) * UP_STEP ** 4
    assert abs(initial_retained / upper_peak - RETAINED_FRACTION) < Decimal("1e-26")
