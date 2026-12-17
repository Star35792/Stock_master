from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Protocol

from app.backtest.fees import (
    LINEAR_COMMISSION_V1,
    FeeModel,
    build_fee_model,
)
from app.backtest.tradability import AShareTradabilityPolicy


@dataclass(frozen=True)
class BrokerOrderRequest:
    symbol: str
    side: str
    quantity: int
    reference_price: Decimal
    trade_date: date
    # Optional execution bar for A-share tradability checks. Set by callers
    # that have authoritative execution-day market data. Callers that do not
    # (e.g. confirmation-time order summary pre-build) should leave the field
    # ``None``; the broker then applies fee model only.
    bar: Any | None = None


@dataclass(frozen=True)
class BrokerFill:
    symbol: str
    side: str
    quantity: int
    price: Decimal
    commission: Decimal
    trade_date: date


@dataclass(frozen=True)
class BrokerPosition:
    """Broker-side position snapshot.

    ``available_quantity`` carries the sellable (T+1-unfrozen) quantity
    semantics; the paper broker leaves it equal to ``quantity``.
    """

    symbol: str
    quantity: int
    available_quantity: int
    average_cost: Decimal


@dataclass(frozen=True)
class BrokerCash:
    """Broker-side cash snapshot. The paper broker has no frozen balance."""

    balance: Decimal
    available_balance: Decimal


@dataclass(frozen=True)
class BrokerOrderSnapshot:
    """Broker-side order state, used to decide cancel semantics."""

    order_id: str
    symbol: str
    side: str
    quantity: int
    filled_quantity: int
    status: str
    trade_date: date


@dataclass(frozen=True)
class BrokerCancelRequest:
    order_id: str
    symbol: str
    trade_date: date
    reason: str | None = None


@dataclass(frozen=True)
class BrokerCancelResult:
    order_id: str
    # cancelled | already_filled | not_found | not_cancellable
    status: str
    message: str


# Callback invoked with each fill that reaches the broker (the paper broker
# fires it synchronously on ``execute``; a live adapter would push asynchronously).
FillCallback = Callable[[BrokerFill], None]


class BrokerLedger(Protocol):
    """Broker-side state backend for the paper broker.

    The abstract :class:`BrokerAdapter` methods do not carry a ``Session``: live
    adapters (QMT/PTrade) hold their own connection state. The paper broker has
    no such connection, so its ``get_positions`` / ``get_cash`` / ``cancel``
    delegate to this ledger, which the service layer implements against the
    local ``paper_*`` tables.
    """

    def load_cash(self) -> BrokerCash: ...

    def load_positions(self) -> list[BrokerPosition]: ...

    def load_order_state(self, order_id: str) -> BrokerOrderSnapshot | None: ...


class BrokerAdapter(Protocol):
    def execute(self, order: BrokerOrderRequest) -> BrokerFill: ...

    def cancel(self, request: BrokerCancelRequest) -> BrokerCancelResult: ...

    def get_positions(self) -> list[BrokerPosition]: ...

    def get_cash(self) -> BrokerCash: ...

    def subscribe_fills(self, callback: FillCallback) -> None: ...


class PaperBrokerAdapter:
    def __init__(
        self,
        *,
        commission_rate: Decimal = Decimal("0.0003"),
        slippage_bps: Decimal = Decimal("2"),
        fee_model: FeeModel | None = None,
        tradability_policy: AShareTradabilityPolicy | None = None,
        ledger: BrokerLedger | None = None,
    ) -> None:
        if fee_model is not None:
            self.fee_model = fee_model
        else:
            if commission_rate < 0:
                raise ValueError("commission_rate must be non-negative")
            if slippage_bps < 0:
                raise ValueError("slippage_bps must be non-negative")
            self.fee_model = build_fee_model(
                fee_model_version=LINEAR_COMMISSION_V1,
                commission_rate=commission_rate,
                slippage_bps=slippage_bps,
            )
        self.tradability_policy = tradability_policy or AShareTradabilityPolicy()
        self._ledger = ledger
        self._fill_callbacks: list[FillCallback] = []

    def execute(self, order: BrokerOrderRequest) -> BrokerFill:
        fill = self.execute_with_tradability(order, enforce_tradability=True)
        self._notify_fill(fill)
        return fill

    def execute_with_tradability(
        self,
        order: BrokerOrderRequest,
        *,
        enforce_tradability: bool,
    ) -> BrokerFill:
        """Run the order through the fee model.

        When ``enforce_tradability`` is true the broker rejects blocked
        directions via :class:`_PaperExecutionBlocked`. Confirmation-time
        callers that already validated tradability separately should pass
        ``enforce_tradability=False`` so the broker only computes fill price
        and fees.
        """
        if order.side not in {"buy", "sell"}:
            raise ValueError("side must be buy or sell")
        if order.quantity <= 0:
            raise ValueError("quantity must be positive")
        if order.reference_price <= 0:
            raise ValueError("reference_price must be positive")
        if enforce_tradability and order.bar is not None:
            tradability = self.tradability_policy.check(order.bar)
            if order.side == "buy" and not tradability.can_buy:
                raise _PaperExecutionBlocked(
                    code="buy_blocked_limit_up_or_suspended",
                    message=tradability.reason or "buy is not tradable",
                )
            if order.side == "sell" and not tradability.can_sell:
                raise _PaperExecutionBlocked(
                    code="sell_blocked_limit_down_or_suspended",
                    message=tradability.reason or "sell is not tradable",
                )
        fee_result = self.fee_model.apply(
            reference_price=order.reference_price,
            quantity=order.quantity,
            side=order.side,
        )
        price = fee_result.fill_price.quantize(
            Decimal("0.000001"), rounding=ROUND_HALF_UP
        )
        commission = fee_result.total_fee.quantize(
            Decimal("0.000001"), rounding=ROUND_HALF_UP
        )
        return BrokerFill(
            symbol=order.symbol,
            side=order.side,
            quantity=order.quantity,
            price=price,
            commission=commission,
            trade_date=order.trade_date,
        )

    def cancel(self, request: BrokerCancelRequest) -> BrokerCancelResult:
        """Cancel a submitted order.

        The paper broker fills synchronously, so there is never a resting order
        to cancel: a known order is either already filled/cancelled or
        ``not_cancellable``. Requires a ledger to inspect order state.
        """
        ledger = self._require_ledger()
        snapshot = ledger.load_order_state(request.order_id)
        if snapshot is None:
            return BrokerCancelResult(
                order_id=request.order_id,
                status="not_found",
                message="order not found",
            )
        if snapshot.status == "filled":
            return BrokerCancelResult(
                order_id=request.order_id,
                status="already_filled",
                message="order already filled",
            )
        if snapshot.status == "cancelled":
            return BrokerCancelResult(
                order_id=request.order_id,
                status="cancelled",
                message="order already cancelled",
            )
        return BrokerCancelResult(
            order_id=request.order_id,
            status="not_cancellable",
            message="paper broker fills synchronously; no resting order to cancel",
        )

    def get_positions(self) -> list[BrokerPosition]:
        return self._require_ledger().load_positions()

    def get_cash(self) -> BrokerCash:
        return self._require_ledger().load_cash()

    def subscribe_fills(self, callback: FillCallback) -> None:
        self._fill_callbacks.append(callback)

    def _require_ledger(self) -> BrokerLedger:
        if self._ledger is None:
            raise BrokerLedgerNotConfigured(
                "paper broker has no ledger backend; "
                "inject a BrokerLedger to query positions/cash or cancel orders"
            )
        return self._ledger

    def _notify_fill(self, fill: BrokerFill) -> None:
        for callback in self._fill_callbacks:
            callback(fill)


class BrokerLedgerNotConfigured(RuntimeError):
    """Raised when a paper broker query needs a ledger but none was injected."""


class _PaperExecutionBlocked(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
