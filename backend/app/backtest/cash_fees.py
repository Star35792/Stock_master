"""Dated fees for an individual mainland cash account with one execution per order."""

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from app.market.cash_trading import CASH_RULES_VERSION, MAX_ORDER, CashInstrument, Side

CENT = Decimal("0.01")
ZERO = Decimal()
COST_VERSION = "main_stock_domestic_equity_etf_costs_v1"
FIRST_STOCK = date(2017, 11, 20)
FIRST_FUND = date(2020, 4, 1)
FUND_REDUCTION = date(2021, 7, 19)
TRANSFER_REDUCTION = date(2022, 4, 29)
STOCK_REDUCTION = date(2023, 8, 28)
VERIFIED_THROUGH = date(2026, 12, 28)


def money(value: Decimal) -> Decimal:
    return value.quantize(CENT, ROUND_HALF_UP)


@dataclass(frozen=True, slots=True)
class Brokerage:
    rate: Decimal = Decimal("0.00015")
    minimum: Decimal = Decimal("5")
    bundled: bool = True

    def __post_init__(self) -> None:
        if (
            not all(isinstance(x, Decimal) and x.is_finite() and x >= 0 for x in (
                self.rate, self.minimum,
            )) or self.rate > Decimal("0.003") or self.minimum != money(self.minimum)
            or type(self.bundled) is not bool
        ):
            raise ValueError("invalid brokerage assumption")


@dataclass(frozen=True, slots=True)
class Rates:
    stamp_duty: Decimal
    transfer: Decimal
    handling: Decimal
    supervision: Decimal


def rates(asset: CashInstrument, day: date, side: Side) -> Rates:
    """Auction rates as fractions of turnover, independent of brokerage bundling."""
    if not isinstance(asset, CashInstrument) or side not in ("buy", "sell"):
        raise ValueError("unsupported product or side")
    stock = asset.kind == "stock"
    start = FIRST_STOCK if stock else FIRST_FUND
    if type(day) is not date or not start <= day <= VERIFIED_THROUGH:
        raise ValueError("date outside reviewed fee history")
    if not stock:
        old = "0.000045" if asset.symbol.endswith(".SH") else "0.0000487"
        return Rates(ZERO, ZERO, Decimal(old if day < FUND_REDUCTION else "0.00004"), ZERO)
    modern = day >= STOCK_REDUCTION
    return Rates(
        Decimal("0.0005" if modern else "0.001") if side == "sell" else ZERO,
        Decimal("0.00001" if day >= TRANSFER_REDUCTION else "0.00002"),
        Decimal("0.0000341" if modern else "0.0000487"), Decimal("0.00002"),
    )


@dataclass(frozen=True, slots=True)
class CashFill:
    side: Side
    fill_price: Decimal
    amount: Decimal
    commission: Decimal
    stamp_duty: Decimal
    transfer_fee: Decimal
    handling_fee: Decimal
    supervision_fee: Decimal
    impact: Decimal

    @property
    def exchange_fee(self) -> Decimal:
        return self.handling_fee + self.supervision_fee

    @property
    def fees(self) -> Decimal:
        return self.commission + self.stamp_duty + self.transfer_fee + self.exchange_fee

    @property
    def total_cost(self) -> Decimal:
        return self.fees + self.impact

    @property
    def cash_change(self) -> Decimal:
        return (self.amount if self.side == "sell" else -self.amount) - self.total_cost


@dataclass(frozen=True, slots=True)
class CashCosts:
    """Stock and ETF brokerage are independent. Impact is paid in cash, never in ticks."""

    stock: Brokerage = Brokerage()
    fund: Brokerage = Brokerage()
    impact_bps: Decimal = Decimal("15")

    def __post_init__(self) -> None:
        if (
            not isinstance(self.stock, Brokerage) or not isinstance(self.fund, Brokerage)
            or not isinstance(self.impact_bps, Decimal) or not self.impact_bps.is_finite()
            or not 0 <= self.impact_bps < 10_000
        ):
            raise ValueError("invalid cost assumptions")

    def quote(
        self, asset: CashInstrument, day: date, side: Side, price: Decimal, quantity: int,
    ) -> CashFill:
        """Price reservations or actual fills. Sellable inventory is checked at order entry."""
        schedule = rates(asset, day, side)
        if (
            type(quantity) is not int or not 0 < quantity <= MAX_ORDER
            or not asset.valid_price(price)
        ):
            raise ValueError("invalid size or off-tick price")
        tariff = self.stock if asset.kind == "stock" else self.fund
        amount = money(quantity*price)
        return CashFill(
            side, price, amount, max(tariff.minimum, money(amount*tariff.rate)),
            money(amount*schedule.stamp_duty), money(amount*schedule.transfer),
            ZERO if tariff.bundled else money(amount*schedule.handling),
            ZERO if tariff.bundled else money(amount*schedule.supervision),
            money(amount*self.impact_bps/10_000),
        )

    def contract(self) -> dict:
        def tariff(broker: Brokerage) -> dict:
            return dict(rate=str(broker.rate), minimum=str(broker.minimum), bundled=broker.bundled)

        return dict(
            research_only=True, trading_rules=CASH_RULES_VERSION, costs=COST_VERSION,
            stock=tariff(self.stock), domestic_equity_etf=tariff(self.fund),
            impact_bps=str(self.impact_bps), impact_model="cash_per_fill",
            rounding="CNY_cent_half_up_per_component", commission_basis="one_fill_per_order",
            stock_start=FIRST_STOCK.isoformat(), fund_start=FIRST_FUND.isoformat(),
            reviewed_through=VERIFIED_THROUGH.isoformat(),
        )


def research_costs(*, stress: bool) -> CashCosts:
    if type(stress) is not bool:
        raise ValueError("explicit cost scenario required")
    broker = Brokerage(bundled=not stress)
    return CashCosts(broker, broker, Decimal(50 if stress else 15))
