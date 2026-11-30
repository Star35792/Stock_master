"""Cash dividend bookkeeping for explicitly supplied research scenarios."""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal


@dataclass(frozen=True)
class ResearchCashDividend:
    symbol: str
    record_date: date
    ex_date: date
    payment_date: date
    cash_per_share: Decimal


@dataclass(frozen=True)
class CashDividendAccrual:
    event: ResearchCashDividend
    eligible_quantity: int
    gross: Decimal
    assumed_tax: Decimal

    @property
    def net(self) -> Decimal:
        return self.gross - self.assumed_tax


class ResearchCashDividendLedger:
    """Track eligibility, accrual and cash payment across the trading timeline."""

    def __init__(
        self,
        events: Sequence[ResearchCashDividend],
        *,
        tax_rate: Decimal,
        calendars: Mapping[str, tuple[date, ...]],
    ) -> None:
        if not tax_rate.is_finite() or not 0 <= tax_rate <= 1:
            raise ValueError("research dividend tax assumption must be between zero and one")
        self.tax_rate = tax_rate
        self.receivable = Decimal(0)
        self.accruals: dict[ResearchCashDividend, CashDividendAccrual] = {}
        self._eligible: dict[ResearchCashDividend, int] = {}
        self._record_days: dict[date, list[ResearchCashDividend]] = defaultdict(list)
        self._ex_days: dict[date, list[ResearchCashDividend]] = defaultdict(list)
        self._payment_days: dict[date, list[ResearchCashDividend]] = defaultdict(list)
        seen = set()
        for event in events:
            key = (event.symbol, event.ex_date)
            days = calendars.get(event.symbol, ())
            if key in seen:
                raise ValueError(f"duplicate research cash dividend: {key}")
            if not event.record_date < event.ex_date <= event.payment_date:
                raise ValueError(f"inconsistent research cash dividend dates: {key}")
            if not event.cash_per_share.is_finite() or event.cash_per_share <= 0:
                raise ValueError(f"invalid cash dividend per share: {key}")
            if event.record_date not in days or event.ex_date not in days:
                raise ValueError(f"research dividend registration or ex session missing: {key}")
            if event.payment_date <= days[-1] and event.payment_date not in days:
                raise ValueError(f"research cash dividend payment session missing: {key}")
            seen.add(key)
            self._record_days[event.record_date].append(event)
            self._ex_days[event.ex_date].append(event)
            self._payment_days[event.payment_date].append(event)

    def accrue_at_open(self, day: date) -> None:
        for event in self._ex_days.get(day, ()):
            quantity = self._eligible[event]
            gross = (quantity * event.cash_per_share).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            tax = (gross * self.tax_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            item = CashDividendAccrual(event, quantity, gross, tax)
            self.accruals[event] = item
            self.receivable += item.net

    def settle_at_close(self, day: date, quantities: Mapping[str, int]) -> Decimal:
        for event in self._record_days.get(day, ()):
            self._eligible[event] = quantities.get(event.symbol, 0)
        cash_paid = sum(
            (self.accruals[event].net for event in self._payment_days.get(day, ())),
            Decimal(0),
        )
        self.receivable -= cash_paid
        return cash_paid
