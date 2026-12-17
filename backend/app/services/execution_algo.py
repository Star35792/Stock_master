"""Execution algorithm: slice a parent order by a participation-rate cap.

The slicer turns one parent order into several limit-price child slices so that
each child's notional stays within ``market_amount × participation_cap``. The
participation basis and impact-rate formula are shared with the P4 cost model
(``app.services.backtest_diagnostics``).
"""

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_FLOOR, Decimal

from app.services.backtest_diagnostics import DEFAULT_PARTICIPATION, impact_rate

# Participation-rate cap default, shared with the P4 cost model's
# ``DEFAULT_PARTICIPATION`` (1%): the same basis ``gross_reference /
# full_day_amount`` applies.
DEFAULT_PARTICIPATION_CAP = DEFAULT_PARTICIPATION


@dataclass(frozen=True)
class ChildSlice:
    index: int
    symbol: str
    side: str
    quantity: int
    reference_price: Decimal
    trade_date: date

    @property
    def notional(self) -> Decimal:
        return Decimal(self.quantity) * self.reference_price


@dataclass(frozen=True)
class SlicePlan:
    symbol: str
    side: str
    total_quantity: int
    reference_price: Decimal
    market_amount: Decimal
    participation_cap: Decimal
    slices: tuple[ChildSlice, ...]

    @property
    def slice_count(self) -> int:
        return len(self.slices)

    @property
    def total_notional(self) -> Decimal:
        return Decimal(self.total_quantity) * self.reference_price

    @property
    def max_slice_notional(self) -> Decimal:
        return self.market_amount * self.participation_cap

    def participation_rates(self) -> tuple[Decimal, ...]:
        """Per-slice participation = slice notional / full-day amount."""
        return tuple(slice_.notional / self.market_amount for slice_ in self.slices)

    @property
    def peak_participation(self) -> Decimal:
        rates = self.participation_rates()
        return max(rates) if rates else Decimal()

    def estimated_impact(self) -> Decimal:
        """Total impact cost using the P4 ``a_share_impact_v1`` formula."""
        return sum(
            slice_.notional * impact_rate(rate)
            for slice_, rate in zip(self.slices, self.participation_rates(), strict=True)
        )


def slice_order(
    *,
    symbol: str,
    side: str,
    quantity: int,
    reference_price: Decimal,
    market_amount: Decimal,
    trade_date: date,
    participation_cap: Decimal = DEFAULT_PARTICIPATION_CAP,
) -> SlicePlan:
    """Slice a parent order into limit-price child slices.

    Each child's notional is bounded by ``market_amount × participation_cap``.
    Raises ``ValueError`` on invalid inputs or when the cap cannot be met even
    by a single share (fail-closed: no silent over-cap execution).
    """
    if side not in {"buy", "sell"}:
        raise ValueError("side must be buy or sell")
    if not isinstance(quantity, int) or quantity <= 0:
        raise ValueError("quantity must be a positive integer")
    if reference_price <= 0:
        raise ValueError("reference_price must be positive")
    if market_amount <= 0:
        raise ValueError("market_amount must be positive")
    if not participation_cap.is_finite() or not 0 < participation_cap <= 1:
        raise ValueError("participation_cap must be in (0,1]")

    max_slice_notional = market_amount * participation_cap
    max_slice_quantity = int(
        (max_slice_notional / reference_price).to_integral_value(rounding=ROUND_FLOOR)
    )
    if max_slice_quantity <= 0:
        raise ValueError(
            "single share notional exceeds the participation cap; cannot slice"
        )

    slice_count = -(-quantity // max_slice_quantity)  # ceil division
    slices = []
    remaining = quantity
    for index in range(slice_count):
        child_quantity = min(max_slice_quantity, remaining)
        slices.append(
            ChildSlice(
                index=index,
                symbol=symbol,
                side=side,
                quantity=child_quantity,
                reference_price=reference_price,
                trade_date=trade_date,
            )
        )
        remaining -= child_quantity
    return SlicePlan(
        symbol=symbol,
        side=side,
        total_quantity=quantity,
        reference_price=reference_price,
        market_amount=market_amount,
        participation_cap=participation_cap,
        slices=tuple(slices),
    )
