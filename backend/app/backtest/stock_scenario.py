"""Opt-in historical stock scenario, never a source of issuer payment facts."""

from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal


class UnsettledStockAction(ValueError):
    """This account held a distribution the stock scenario cannot settle."""


@dataclass(frozen=True)
class ExDateEvent:
    cash_per_share: Decimal
    extra_shares: Decimal
    kind: str
    rights_terms: tuple[Decimal, Decimal] | None = None
    # Only set by the loader after checking the original, unmerged components.
    share_components_checked: bool = False

    @property
    def priced_rights(self) -> bool:
        return (
            self.kind == "unsupported" and self.rights_terms is not None
            and not self.cash_per_share and not self.extra_shares
            and all(x.is_finite() and x > 0 for x in self.rights_terms)
        )


@dataclass(frozen=True)
class StockExecutionStress:
    """One account per instance. Estimated share credits never resolve the strict replay."""

    fractional: str = "block"
    decline_rights: bool = False
    star_minimum: bool = False
    adjustments: list[dict] = field(default_factory=list, init=False, compare=False)

    def __post_init__(self) -> None:
        if (
            self.fractional not in {"block", "floor", "ceil"}
            or type(self.decline_rights) is not bool or type(self.star_minimum) is not bool
        ):
            raise ValueError("invalid stock execution stress")

    def reject_quantity(self, symbol: str, side: str, quantity: int, held: int) -> bool:
        """Check final order quantity after distributions, retries and cash sizing."""
        star = symbol.endswith(".SH") and symbol.startswith(("688", "689"))
        return (
            self.star_minimum and star and quantity < 200
            and not (side == "sell" and held == quantity)
        )

    def decline(self, event: ExDateEvent, day: date, symbol: str, held: int) -> bool:
        if not self.decline_rights or not event.priced_rights or not event.rights_terms:
            return False
        ratio, price = event.rights_terms
        self.adjustments.append(dict(
            day=day, symbol=symbol, kind="declined_rights", held=held,
            ratio=ratio, price=price, added=0, cash_effect=Decimal(),
        ))
        return True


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
    stress: StockExecutionStress | None = None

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
                if self.stress and self.stress.decline(event, day, symbol, held):
                    continue
                raise UnsettledStockAction(f"unsupported held action for {symbol} on {day}")
            if (
                event.rights_terms is not None
                or not event.cash_per_share.is_finite()
                or event.cash_per_share < 0
                or not event.extra_shares.is_finite()
                or event.extra_shares < 0
                or (event.cash_per_share > 0) != (event.kind in {"cash_dividend", "mixed"})
                or (event.extra_shares > 0) != (event.kind in {"bonus_share", "mixed"})
            ):
                raise ValueError(f"incomplete distribution for {symbol} on {day}")
            if (
                self.stress and event.kind in {"bonus_share", "mixed"}
                and not event.share_components_checked
            ):
                raise UnsettledStockAction(
                    f"unchecked share components for {symbol} on {day}"
                )
            extra = held * event.extra_shares
            if extra != extra.to_integral_value():
                stress = self.stress
                if not stress or stress.fractional == "block":
                    raise UnsettledStockAction(
                        f"unresolved fractional distribution for {symbol} on {day}"
                    )
                mode = ROUND_FLOOR if stress.fractional == "floor" else ROUND_CEILING
                credit = extra.to_integral_value(rounding=mode)
                stress.adjustments.append(dict(
                    day=day, symbol=symbol, kind="estimated_shares", held=held,
                    ratio=event.extra_shares, cash_per_share=event.cash_per_share,
                    theoretical=extra, added=int(credit), difference=credit-extra,
                    rounding=stress.fractional,
                ))
                extra = credit
            quantities[symbol] += int(extra)
            gross = (held * event.cash_per_share).quantize(Decimal("0.01"), ROUND_HALF_UP)
            tax = (gross * self.tax_rate).quantize(Decimal("0.01"), ROUND_HALF_UP)
            cash_due += gross - tax
        return cash_due
