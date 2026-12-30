"""Research-only review of an income position against the risk of its entry signal.

The caller supplies the frozen observations for a single uninterrupted holding.
No price forecast, later corporate action or prospective replacement enters the rule.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum
from fractions import Fraction
from functools import cached_property

SEPARATION = 20


class Decision(StrEnum):
    MISSING = "missing"
    HOLD = "hold"
    WATCH = "watch"
    EXIT = "exit"


def _positive(value: Decimal) -> bool:
    return isinstance(value, Decimal) and value.is_finite() and value > 0


def _validate(volatility: Decimal | None, yield_score: Fraction | None) -> None:
    if volatility is not None and not _positive(volatility):
        raise ValueError("expected positive fixed-point volatility or missing evidence")
    if yield_score is not None and (not isinstance(yield_score, Fraction) or yield_score <= 0):
        raise ValueError("expected a positive exact income ratio or missing evidence")


@dataclass(frozen=True)
class Entry:
    """Buy signal terms, activated only by a later fill. A re-entry needs a fresh anchor."""

    symbol: str
    signal: date
    opened: date
    weight: Decimal
    volatility: Decimal | None
    yield_score: Fraction | None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.symbol, str)
            or not self.symbol.strip()
            or type(self.signal) is not date
            or type(self.opened) is not date
        ):
            raise ValueError("entry needs a symbol and dated evidence")
        if self.opened <= self.signal or not _positive(self.weight) or self.weight > 1:
            raise ValueError("invalid entry chronology or seat budget")
        _validate(self.volatility, self.yield_score)

    @cached_property
    def limits(self) -> tuple[Fraction, Fraction] | None:
        if self.volatility is None or self.yield_score is None:
            return None
        sigma = Fraction(self.volatility)
        return Fraction(self.weight) * sigma, self.yield_score / sigma


@dataclass(frozen=True, slots=True)
class Mark:
    """One settled close. The session number counts trading days, including missing signals."""

    symbol: str
    session: int
    day: date
    quantity: int
    close: Decimal
    equity: Decimal
    volatility: Decimal | None
    yield_score: Fraction | None

    def __post_init__(self) -> None:
        if type(self.session) is not int or self.session < 0 or type(self.day) is not date:
            raise ValueError("invalid observation clock")
        if (
            type(self.quantity) is not int
            or self.quantity <= 0
            or not _positive(self.close)
            or not _positive(self.equity)
        ):
            raise ValueError("invalid position or marked equity")
        _validate(self.volatility, self.yield_score)


def _breach(entry: Entry, mark: Mark) -> bool | None:
    if entry.limits is None or mark.volatility is None or mark.yield_score is None:
        return None
    risk_limit, income_per_risk = entry.limits
    sigma = Fraction(mark.volatility)
    # Compare full-precision products, including a holding exactly on either boundary.
    return (
        mark.quantity * Fraction(mark.close) * sigma > Fraction(mark.equity) * risk_limit
        and mark.yield_score < income_per_risk * sigma
    )


def review(entry: Entry, current: Mark, previous: Mark | None = None) -> Decision:
    """Require both conditions at two closes exactly twenty sessions apart."""
    if current.symbol != entry.symbol or current.day < entry.opened:
        raise ValueError("current observation is outside the holding")
    if previous is not None and (
        previous.symbol != entry.symbol
        or not entry.opened <= previous.day < current.day
        or current.session - previous.session != SEPARATION
    ):
        raise ValueError("invalid prior holding observation")
    breach = _breach(entry, current)
    if breach is None:
        return Decision.MISSING
    if not breach:
        return Decision.HOLD
    if previous is not None and _breach(entry, previous):
        return Decision.EXIT
    return Decision.WATCH
