"""Ordinary mainland cash-account auction rules for individually verified instruments."""

import re
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from app.market.stock_board import StockBoard, stock_board

CASH_RULES_VERSION = "main_stock_domestic_equity_etf_v1"
LOT = 100
MAX_ORDER = 1_000_000
Kind = Literal["stock", "domestic_equity_etf"]
Side = Literal["buy", "sell"]
MAIN = frozenset((StockBoard.SH_MAIN, StockBoard.SZ_MAIN))
_ETF = re.compile(r"(?:5[168][0-9]{4}\.SH|15[0-9]{4}\.SZ)")


@dataclass(frozen=True, slots=True)
class CashInstrument:
    """The caller must supply a dated classification. An ETF prefix alone proves no rights."""

    symbol: str
    kind: Kind
    evidence: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.evidence, str) or not self.evidence.strip()
            or not isinstance(self.symbol, str) or self.symbol != self.symbol.upper()
        ):
            raise ValueError("unverified cash instrument")
        if self.kind == "stock":
            if stock_board(self.symbol) not in MAIN:
                raise ValueError("outside the main-board account")
        elif self.kind != "domestic_equity_etf" or not _ETF.fullmatch(self.symbol):
            raise ValueError("unsupported product or listing code")

    @property
    def tick(self) -> Decimal:
        return Decimal("0.01" if self.kind == "stock" else "0.001")

    def valid_price(self, price: Decimal | None) -> bool:
        return (
            isinstance(price, Decimal) and price.is_finite() and price > 0
            and price % self.tick == 0
        )

    def price_limits(
        self, reference: Decimal, band: Decimal,
    ) -> tuple[Decimal, Decimal]:
        """Upper then lower. Use only a verified, already adjusted exchange reference."""
        allowed = ("0.05", "0.10") if self.kind == "stock" else ("0.10", "0.20")
        if (
            not self.valid_price(reference) or not isinstance(band, Decimal)
            or not band.is_finite() or band not in tuple(map(Decimal, allowed))
        ):
            raise ValueError("missing or unsupported auction reference")
        tick = self.tick
        up = (reference*(1+band)).quantize(tick, ROUND_HALF_UP)
        down = (reference*(1-band)).quantize(tick, ROUND_HALF_UP)
        return max(up, reference+tick), max(tick, min(down, reference-tick))


def quantity_rejection(
    side: Side, quantity: int, *, held: int, sellable: int,
) -> str | None:
    """Sellable excludes same-day additions and any frozen or uncredited rights."""
    if (
        side not in ("buy", "sell") or type(held) is not int or type(sellable) is not int
        or not 0 <= sellable <= held
    ):
        raise ValueError("invalid order or inventory")
    if type(quantity) is not int or not 0 < quantity <= MAX_ORDER:
        return "invalid_quantity"
    if side == "buy":
        return "buy_lot" if quantity % LOT else None
    if quantity > sellable:
        return "not_sellable"
    if quantity % LOT and (sellable-quantity) % LOT:
        return "split_odd_lot"
    return None


@dataclass(frozen=True, slots=True)
class Auction:
    """Dated opening checks for close-frozen limit orders. Touches are conservatively vetoed."""

    instrument: CashInstrument
    day: date
    trusted: bool
    trading: bool
    buy_allowed: bool
    opening: Decimal | None
    upper: Decimal | None
    lower: Decimal | None

    def rejection(
        self, *, signal: date, side: Side, quantity: int, held: int, sellable: int, limit: Decimal,
    ) -> str | None:
        if type(self.day) is not date or type(signal) is not date or self.day <= signal:
            return "not_after_signal"
        reason = quantity_rejection(side, quantity, held=held, sellable=sellable)
        if reason:
            return reason
        if self.trusted is not True or self.trading is not True:
            return "no_trusted_open"
        if side == "buy" and self.buy_allowed is not True:
            return "buy_permission"
        if not all(self.instrument.valid_price(p) for p in (
            self.opening, self.lower, self.upper, limit,
        )):
            return "missing_or_off_tick"
        if not self.lower <= self.opening <= self.upper or self.lower == self.upper:
            return "inconsistent_band"
        if not self.lower <= limit <= self.upper:
            return "limit_outside_band"
        if side == "buy":
            if self.opening == self.upper:
                return "limit_up"
            return "above_limit" if self.opening > limit else None
        if self.opening == self.lower:
            return "limit_down"
        return "below_limit" if self.opening < limit else None
