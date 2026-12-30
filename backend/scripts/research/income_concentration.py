"""Read-only concentration of marked stock positions, independent of order decisions."""

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal as D, localcontext

from scripts.research.mixed_account_market import UNKNOWN
from scripts.research.mixed_cash_orders import INDUSTRY, SYMBOL

ZERO = D()


@dataclass(slots=True)
class _Peak:
    weight: D | None = None
    label: str | None = None
    day: date | None = None
    over_days: int = 0

    def observe(self, values, equity, day, budget):
        largest = max(values.values())
        self.over_days += largest > budget * equity
        weight = largest / equity
        if self.weight is None or weight > self.weight:
            self.weight = weight
            self.day = day
            self.label = min(label for label, amount in values.items() if amount == largest)


class Concentration:
    """Stream one post-settlement observation per close. Weights are fractions of NAV."""

    def __init__(self):
        self._closes = self._held = self._count = self._unknown = 0
        self._cash = self._due = self._effective = ZERO
        self._symbol, self._industry = _Peak(), _Peak()
        self._last = None

    def observe(self, book, market):
        day = market.day
        if (
            len(book.days) != self._closes + 1
            or len(book.equity) != len(book.days)
            or day != book.days[-1]
            or self._last is not None
            and day <= self._last
        ):
            raise ValueError("missing, repeated or mismatched concentration close")
        equity, cash, due = book.equity[-1], book.cash, book.stocks.receivable
        with localcontext(prec=28, rounding=ROUND_HALF_EVEN):
            values, sectors = {}, {}
            stock = squares = ZERO
            for symbol, shares in book.holdings.items():
                price = book.prices[symbol]
                if (
                    type(shares) is not int
                    or shares <= 0
                    or not isinstance(price, D)
                    or not price.is_finite()
                    or price <= 0
                ):
                    raise ValueError("invalid marked holding")
                amount = values[symbol] = price * shares
                stock += amount
                squares += amount * amount
                sector = market.industry(symbol) or UNKNOWN
                sectors[sector] = sectors.get(sector, ZERO) + amount
            if (
                not all(isinstance(x, D) and x.is_finite() for x in (equity, cash, due))
                or equity <= 0
                or cash < 0
                or due < 0
                or equity != stock + cash + due
            ):
                raise ValueError("concentration requires balanced pure stock equity")

            self._closes += 1
            self._last = day
            self._cash += cash / equity
            self._due += due / equity
            if values:
                self._held += 1
                self._count += len(values)
                self._unknown += UNKNOWN in sectors
                # Inverse Herfindahl index inside the stock sleeve; cash is not a holding.
                self._effective += stock * stock / squares
                self._symbol.observe(values, equity, day, SYMBOL)
                self._industry.observe(sectors, equity, day, INDUSTRY)

    def finish(self, book):
        if (
            book.failure is not None
            or not self._closes
            or self._closes != len(book.days)
            or self._closes != len(book.equity)
            or self._last != book.days[-1]
        ):
            raise ValueError("incomplete concentration calendar")
        with localcontext(prec=28, rounding=ROUND_HALF_EVEN):
            return dict(
                held_days=self._held,
                mean_count=D(self._count) / self._held if self._held else None,
                mean_effective=self._effective / self._held if self._held else None,
                peak_symbol_weight=self._symbol.weight,
                peak_symbol=self._symbol.label,
                peak_symbol_day=self._symbol.day,
                peak_industry_weight=self._industry.weight,
                peak_industry=self._industry.label,
                peak_industry_day=self._industry.day,
                symbol_over_days=self._symbol.over_days,
                industry_over_days=self._industry.over_days,
                unknown_industry_days=self._unknown,
                mean_cash_weight=self._cash / self._closes,
                mean_receivable_weight=self._due / self._closes,
            )
