"""Industry breadth on marked stock holdings, after the account's concentration checks."""

from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal as D, localcontext

from scripts.research.mixed_account_market import UNKNOWN

ZERO = D()


class IndustryRisk:
    """Accumulate daily industry diagnostics without retaining holdings or changing the book."""

    def __init__(self):
        self._last = None
        self._closes = self._held = self._unknown = 0
        self._count = self._repeated = self._redundant = 0
        self._effective = ZERO

    def observe(self, book, market):
        day = market.day
        if (
            type(day) is not date
            or len(book.days) != self._closes + 1
            or len(book.equity) != len(book.days)
            or day != book.days[-1]
            or (self._last is not None and day <= self._last)
        ):
            raise ValueError("missing, repeated or mismatched industry close")

        if book.holdings:
            with localcontext(prec=28, rounding=ROUND_HALF_EVEN):
                amounts = {}
                for symbol, shares in book.holdings.items():
                    label = market.industry(symbol) or UNKNOWN
                    price = book.prices[symbol]
                    if (
                        type(shares) is not int
                        or shares <= 0
                        or not isinstance(price, D)
                        or not price.is_finite()
                        or price <= 0
                    ):
                        raise ValueError("invalid industry position")
                    amounts[label] = amounts.get(label, ZERO) + price * shares
                # Square after combining names in each sector. Cash never contributes.
                stock = sum(amounts.values(), ZERO)
                squares = sum((value * value for value in amounts.values()), ZERO)
                self._effective += stock * stock / squares
            extra = len(book.holdings) - len(amounts)
            self._held += 1
            self._count += len(amounts)
            self._repeated += extra > 0
            self._redundant += extra
            self._unknown += UNKNOWN in amounts
        self._closes += 1
        self._last = day

    def finish(self, book):
        if (
            book.failure is not None
            or not self._closes
            or self._closes != len(book.days)
            or self._closes != len(book.equity)
            or self._last != book.days[-1]
        ):
            raise ValueError("incomplete industry calendar")
        with localcontext(prec=28, rounding=ROUND_HALF_EVEN):
            return dict(
                held_days=self._held,
                unknown_industry_days=self._unknown,
                mean_industries=D(self._count) / self._held if self._held else None,
                mean_effective_industries=self._effective / self._held if self._held else None,
                repeated_industry_days=self._repeated,
                redundant_stock_days=self._redundant,
            )
