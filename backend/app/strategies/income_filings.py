"""Year-on-year weakness while profit is still positive, using one issuer edition."""

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Literal


@dataclass(frozen=True, slots=True)
class Change:
    symbol: str
    day: date
    year: int
    batch_id: int
    sha256: str
    sector: Literal["ordinary", "bank"]
    profit: Decimal
    prior_profit: Decimal
    cash: Decimal | None = None
    prior_cash: Decimal | None = None
    npl_pct: Decimal | None = None
    prior_npl_pct: Decimal | None = None
    profit_down: bool = field(init=False)
    confirmed: bool = field(init=False)

    def __post_init__(self):
        cash = self.cash, self.prior_cash
        rates = self.npl_pct, self.prior_npl_pct
        if self.sector not in ("ordinary", "bank"):
            raise ValueError("wrong comparison domain")
        bank = self.sector == "bank"
        if any(v is not None for v in (cash if bank else rates)):
            raise ValueError("operating cash and loan ratios cannot be mixed")
        current, prior = rates if bank else cash
        amounts = self.profit, self.prior_profit, current, prior
        if (
            current is None
            or prior is None
            or any(not isinstance(v, Decimal) or not v.is_finite() for v in amounts)
        ):
            raise ValueError("expected finite fixed-point figures")
        if min(self.profit, self.prior_profit) <= 0:
            raise ValueError("expected positive comparable profits")
        if bank:
            if not (0 <= current <= 100 and 0 <= prior <= 100):
                raise ValueError("invalid nonperforming loan percentage")
            weaker = current > prior
        else:
            if min(current, prior) <= 0:
                raise ValueError("expected positive operating cash flows")
            weaker = current < prior
        object.__setattr__(self, "profit_down", self.profit < self.prior_profit)
        object.__setattr__(self, "confirmed", self.profit_down and weaker)
