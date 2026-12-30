"""Predeclared book limits for the 20261229-1610 income study."""

from decimal import Decimal
from types import MappingProxyType

from scripts.research.mixed_cash_orders import SeatBudget
from scripts.research.pure_stock_signals import Signals

FULL = "income_five"
THREE = "income_three_60"
FIVE = "income_five_60"
EIGHT = "income_eight_60"
BUDGETS = MappingProxyType(
    {
        FULL: SeatBudget(5, Decimal(".20")),
        THREE: SeatBudget(3, Decimal(".20")),
        FIVE: SeatBudget(5, Decimal(".12")),
        EIGHT: SeatBudget(8, Decimal(".075")),
    }
)


def policy(name: str) -> Signals:
    """Give this account its own limit without mutating the reference policy."""
    active = Signals("exit_daily")
    active.budget = BUDGETS[name]
    return active
