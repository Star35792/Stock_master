"""Opt-in historical stock scenario, never a source of issuer payment facts."""

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal


class UnsettledStockAction(ValueError):
    """This account held a distribution the stock scenario cannot settle."""


@dataclass(frozen=True)
class ExDateEvent:
    cash_per_share: Decimal
    extra_shares: Decimal
    kind: str


@dataclass(frozen=True)
class StockReplayScenario:
    """Assume prior-close eligibility, shares at open and cash at close.

    Missing record/payment dates cannot certify actual settlement. No proceeds
    finance ex-day orders. Unsupported events only block actual exposure.
    """

    events: dict[date, dict[str, ExDateEvent]]
    industries: dict[date, dict[str, str]]
    tax_rate: Decimal = Decimal(0)
    use_plan_quantities: bool = False

    def __post_init__(self) -> None:
        if not self.tax_rate.is_finite() or not 0 <= self.tax_rate <= 1:
            raise ValueError("invalid stock scenario tax rate")

    def apply_at_open(
        self,
        day: date,
        quantities: dict[str, int],
        quoted: set[str],
    ) -> Decimal:
        cash_due = Decimal()
        for symbol, event in self.events.get(day, {}).items():
            held = quantities.get(symbol, 0)
            if not held:
                continue
            if symbol not in quoted:
                raise UnsettledStockAction(f"missing ex-date quote for {symbol} on {day}")
            if event.kind not in {"cash_dividend", "bonus_share", "mixed"}:
                raise UnsettledStockAction(f"unsupported held action for {symbol} on {day}")
            if (
                not event.cash_per_share.is_finite()
                or event.cash_per_share < 0
                or not event.extra_shares.is_finite()
                or event.extra_shares < 0
                or (event.cash_per_share > 0) != (event.kind in {"cash_dividend", "mixed"})
                or (event.extra_shares > 0) != (event.kind in {"bonus_share", "mixed"})
            ):
                raise ValueError(f"incomplete distribution for {symbol} on {day}")
            extra = held * event.extra_shares
            if extra != extra.to_integral_value():
                raise UnsettledStockAction(
                    f"unresolved fractional distribution for {symbol} on {day}"
                )
            quantities[symbol] += int(extra)
            gross = (held * event.cash_per_share).quantize(Decimal("0.01"), ROUND_HALF_UP)
            tax = (gross * self.tax_rate).quantize(Decimal("0.01"), ROUND_HALF_UP)
            cash_due += gross - tax
        return cash_due
