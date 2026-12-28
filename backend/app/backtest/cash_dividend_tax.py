"""Research-only FIFO for an individual's mainland ordinary-share cash dividends.

The caller owns the market calendar, security eligibility, fills, corporate-action
facts and cash settlement. Submit one close per session, including unchanged days.
This ledger neither books dividend cash nor estimates the value of stock dividends.
"""

from calendar import monthrange
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from app.market.stock_board import StockBoard, stock_board

VERSION = "main_board_cash_dividend_fifo_v1"
_ZERO = Decimal(0)
_CENT = Decimal("0.01")
_SHORT, _MEDIUM = Decimal("0.20"), Decimal("0.10")
_BRACKETS = {_ZERO: "0", _MEDIUM: "10", _SHORT: "20"}
_BOARDS = {StockBoard.SH_MAIN, StockBoard.SZ_MAIN}


def _money(value: Decimal) -> Decimal:
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def _anniversary(start: date, months: int) -> date:
    year, month = divmod(start.year * 12 + start.month - 1 + months, 12)
    month += 1
    return date(year, month, min(start.day, monthrange(year, month)[1]))


def holding_rate(acquired: date, sold: date) -> Decimal:
    """Natural calendar boundaries, with the sale on the anniversary still inclusive."""
    if type(acquired) is not date or type(sold) is not date or sold <= acquired:
        raise ValueError("expected a sale after acquisition")
    if sold <= _anniversary(acquired, 1):
        return _SHORT
    if sold <= _anniversary(acquired, 12):
        return _MEDIUM
    return _ZERO


@dataclass(frozen=True, slots=True)
class CashRight:
    ex_date: date
    record_date: date
    proxy: bool
    cash_per_share: Decimal


@dataclass(frozen=True, slots=True)
class TaxLot:
    acquired: date
    quantity: int
    rights: tuple[CashRight, ...] = ()

    @property
    def per_share(self) -> Decimal:
        return sum((event.cash_per_share for event in self.rights), _ZERO)


@dataclass(frozen=True, slots=True)
class SaleLine:
    trade_date: date
    symbol: str
    lot: TaxLot
    rate: Decimal
    basis: Decimal
    tax: Decimal


@dataclass(frozen=True, slots=True)
class Movement:
    symbol: str
    opening: int
    buys: int
    sells: int
    credits: int
    right: CashRight | None

    @property
    def closing(self) -> int:
        return self.opening + self.buys + self.credits - self.sells

    @property
    def basis(self) -> Decimal:
        return self.opening * self.right.cash_per_share if self.right else _ZERO

    @property
    def gross(self) -> Decimal:
        return _money(self.basis)


@dataclass(frozen=True, slots=True)
class TaxDay:
    trade_date: date
    movements: tuple[Movement, ...]
    lines: tuple[SaleLine, ...]
    gross: Decimal
    tax: Decimal


def _settle(
    day: date, change: Movement, lots: tuple[TaxLot, ...],
) -> tuple[tuple[TaxLot, ...], list[SaleLine]]:
    # All previous-close lots earn the dividend, even those sold at this open.
    if change.right:
        lots = tuple(replace(lot, rights=(*lot.rights, change.right)) for lot in lots)
    net = change.closing - change.opening
    if net >= 0:
        return ((*lots, TaxLot(day, net)) if net else lots), []

    unsold = []
    lines = []
    remaining = -net
    raw_tax = _ZERO
    for lot in lots:
        if not remaining:
            unsold.append(lot)
            continue
        quantity = min(lot.quantity, remaining)
        rate = holding_rate(lot.acquired, day)
        basis = quantity * lot.per_share
        # Prefix differences allocate a single per-security daily cent rounding.
        updated = raw_tax + basis * rate
        lines.append(SaleLine(
            day, change.symbol, replace(lot, quantity=quantity), rate, basis,
            _money(updated) - _money(raw_tax),
        ))
        raw_tax = updated
        remaining -= quantity
        if quantity < lot.quantity:
            unsold.append(replace(lot, quantity=lot.quantity - quantity))
    if remaining:
        raise ValueError("uncovered FIFO sale")
    return tuple(unsold), lines


def _mapping(data: Mapping | None) -> Mapping:
    if data is None:
        return {}
    if not isinstance(data, Mapping):
        raise ValueError("expected a symbol mapping")
    for symbol in data:
        if (
            not isinstance(symbol, str) or symbol != symbol.upper()
            or stock_board(symbol) not in _BOARDS
        ):
            raise ValueError("expected an ordinary main-board stock")
    return data


class CashDividendTaxLedger:
    """Start empty. Each close returns the one tax debit to apply before new orders."""

    def __init__(self, *, retain_days: bool = True):
        if type(retain_days) is not bool:
            raise ValueError("retain_days must be boolean")
        self._retain = retain_days
        self._days: list[TaxDay] = []
        self._previous: date | None = None
        self._count = 0
        self._lots: dict[str, tuple[TaxLot, ...]] = {}
        self._gross = self._basis = _ZERO
        self._dividends = self._proxy = self._credits = self._shares = 0
        self._by_rate = {key: dict(basis=_ZERO, tax=_ZERO) for key in _BRACKETS.values()}
        self._today_raw: dict[str, Decimal] = {}

    @property
    def positions(self) -> dict[str, int]:
        return {s: sum(lot.quantity for lot in lots) for s, lots in self._lots.items()}

    @property
    def days(self) -> tuple[TaxDay, ...]:
        return tuple(self._days)

    @property
    def lots(self) -> dict[str, tuple[TaxLot, ...]]:
        return self._lots.copy()

    def close(
        self, day: date, *,
        buys: Mapping[str, int] | None = None,
        sells: Mapping[str, int] | None = None,
        dividends: Mapping[str, Decimal] | None = None,
        credits: Mapping[str, int] | None = None,
        record_dates: Mapping[str, date | None] | None = None,
    ) -> TaxDay:
        """Register gross cash per old share on the ex-date and settle net changes.

        Credits are additional shares actually booked. A known record date other than
        the previous session requires a separate entitlement history and is rejected.
        """
        if type(day) is not date or (self._previous and day <= self._previous):
            raise ValueError("duplicate or unordered close")
        if not any(x is not None for x in (buys, sells, dividends, credits, record_dates)):
            return self._record(TaxDay(day, (), (), _ZERO, _ZERO), self._lots)

        buys, sells, credits = map(_mapping, (buys, sells, credits))
        dividends, record_dates = map(_mapping, (dividends, record_dates))
        if any(
            type(q) is not int or q <= 0
            for data in (buys, sells, credits) for q in data.values()
        ):
            raise ValueError("expected positive whole shares")
        if any(
            not isinstance(p, Decimal) or not p.is_finite() or p <= 0 for p in dividends.values()
        ):
            raise ValueError("expected a positive gross cash dividend per share")
        if not record_dates.keys() <= dividends.keys() or any(
            d is not None and (type(d) is not date or d != self._previous)
            for d in record_dates.values()
        ):
            raise ValueError("record date must match the previous session")

        # Stage immutable lots for every affected symbol before changing any balance.
        holdings = self._lots.copy()
        movements, lines = [], []
        for symbol in sorted(buys.keys() | sells.keys() | credits.keys() | dividends.keys()):
            lots = holdings.get(symbol, ())
            opening = sum(lot.quantity for lot in lots)
            if sells.get(symbol, 0) > opening or (symbol in credits and not opening):
                raise ValueError("uncovered sale or grant without prior shares")
            right = None
            if opening and symbol in dividends:
                if self._previous is None or self._previous <= date(2015, 9, 8):
                    raise ValueError("record date outside the reviewed tax regime")
                right = CashRight(
                    day, self._previous, record_dates.get(symbol) is None, dividends[symbol],
                )
            change = Movement(
                symbol, opening, buys.get(symbol, 0), sells.get(symbol, 0),
                credits.get(symbol, 0), right,
            )
            after, sold = _settle(day, change, lots)
            if sum(lot.quantity for lot in after) != change.closing:
                raise ValueError("unbalanced closing inventory")
            if after:
                holdings[symbol] = after
            else:
                holdings.pop(symbol, None)
            movements.append(change)
            lines.extend(sold)
        result = TaxDay(
            day, tuple(movements), tuple(lines),
            sum((m.gross for m in movements), _ZERO), sum((line.tax for line in lines), _ZERO),
        )
        return self._record(result, holdings)

    def _record(self, result: TaxDay, holdings: dict[str, tuple[TaxLot, ...]]) -> TaxDay:
        self._previous = result.trade_date
        self._count += 1
        self._lots = holdings
        self._gross += result.gross
        self._today_raw = {}
        for m in result.movements:
            if m.right:
                self._dividends += 1
                self._proxy += int(m.right.proxy)
                self._basis += m.basis
            self._credits += int(m.credits > 0)
            self._shares += m.credits
        for line in result.lines:
            row = self._by_rate[_BRACKETS[line.rate]]
            row["basis"] += line.basis
            row["tax"] += line.tax
            prior = self._today_raw.get(line.symbol, _ZERO)
            self._today_raw[line.symbol] = prior + line.basis * line.rate
        if self._retain:
            self._days.append(result)
        return result

    def summary(self) -> dict:
        """The hypothetical additional tax is informational. No sale is executed."""
        remaining = pending = _ZERO
        for symbol, lots in self._lots.items():
            actual = self._today_raw.get(symbol, _ZERO)
            total = actual
            for lot in lots:
                if lot.rights:
                    basis = lot.quantity * lot.per_share
                    remaining += basis
                    total += basis * holding_rate(lot.acquired, self._previous)
            pending += _money(total) - _money(actual)
        sold = sum((row["basis"] for row in self._by_rate.values()), _ZERO)
        if sold + remaining != self._basis:
            raise ValueError("cash dividend basis mismatch")
        return dict(
            version=VERSION, days=self._count, gross=self._gross, basis=self._basis,
            sold_basis=sold, remaining_basis=remaining, pending_tax=pending,
            tax=sum((row["tax"] for row in self._by_rate.values()), _ZERO),
            by_rate={key: row.copy() for key, row in self._by_rate.items()},
            dividends=self._dividends, proxy_dividends=self._proxy,
            credit_events=self._credits, credit_shares=self._shares,
        )
