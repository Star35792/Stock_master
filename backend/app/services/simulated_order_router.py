"""Simulated order router: the paper path through the generic OMS state machine.

The router walks one order through ``created -> submitted -> matched``, deciding
the terminal state from :func:`app.trade.simulated_matching.match_order`. A live
broker would replace only the matching step with its own fill reports, keeping
the same state machine. This is the reference path for the P6 acceptance test
「名单 → 订单 → 撮合」.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy.orm import Session

from app.backtest.tradability import AShareTradabilityPolicy
from app.models.trade import TradingOrder
from app.services.order_state_machine import OrderStateMachineService
from app.services.trading_circuit import TradingCircuitService
from app.trade import BrokerOrderRequest
from app.trade.order_state import ORDER_STATUS_CREATED
from app.trade.simulated_matching import match_order


@dataclass(frozen=True)
class TradingOrderRead:
    order_id: int
    client_order_id: str
    account_id: int
    venue: str
    symbol: str
    side: str
    order_type: str
    limit_price: Decimal | None
    order_quantity: int
    filled_quantity: int
    status: str
    trade_date: date
    rejection_reason: str | None


def _to_read(order: TradingOrder) -> TradingOrderRead:
    return TradingOrderRead(
        order_id=order.id,
        client_order_id=order.client_order_id,
        account_id=order.account_id,
        venue=order.venue,
        symbol=order.symbol,
        side=order.side,
        order_type=order.order_type,
        limit_price=Decimal(order.limit_price) if order.limit_price is not None else None,
        order_quantity=order.order_quantity,
        filled_quantity=order.filled_quantity,
        status=order.status,
        trade_date=order.trade_date,
        rejection_reason=order.rejection_reason,
    )


class SimulatedOrderRouter:
    def __init__(
        self,
        *,
        state_machine: OrderStateMachineService | None = None,
        circuit_service: TradingCircuitService | None = None,
        tradability_policy: AShareTradabilityPolicy | None = None,
    ) -> None:
        self.state_machine = state_machine or OrderStateMachineService()
        self.circuit_service = circuit_service or TradingCircuitService()
        self.tradability_policy = tradability_policy or AShareTradabilityPolicy()

    def submit(
        self,
        db: Session,
        *,
        client_order_id: str,
        account_id: int,
        symbol: str,
        side: str,
        order_type: str,
        order_quantity: int,
        trade_date: date,
        limit_price: Decimal | None = None,
        bar=None,
        max_fill_quantity: int | None = None,
        idempotency_key: str,
    ) -> TradingOrderRead:
        """Create, submit and match one paper order.

        Repeating the same ``client_order_id`` replays the already-reached state
        instead of re-matching (idempotent). The circuit breaker is consulted
        before any order is created.
        """
        self.circuit_service.assert_not_halted(db)
        order = self.state_machine.create_order(
            db,
            client_order_id=client_order_id,
            account_id=account_id,
            venue="paper",
            symbol=symbol,
            side=side,
            order_type=order_type,
            limit_price=limit_price,
            order_quantity=order_quantity,
            trade_date=trade_date,
            idempotency_key=idempotency_key,
        )
        if order.status != ORDER_STATUS_CREATED:
            return _to_read(order)

        order = self.state_machine.submit(
            db,
            order=order,
            idempotency_key=f"{idempotency_key}:submit",
        )

        reference_price = limit_price
        if order_type == "market":
            # A market order fills at the open; a reference equal to the open
            # makes the limit-price reachability check pass unconditionally.
            reference_price = getattr(bar, "open", None)
            if reference_price is None:
                reference_price = Decimal()
        broker_order = BrokerOrderRequest(
            symbol=symbol,
            side=side,
            quantity=order_quantity,
            reference_price=reference_price,
            trade_date=trade_date,
            bar=bar,
        )
        result = match_order(
            broker_order,
            bar,
            tradability_policy=self.tradability_policy,
            max_fill_quantity=max_fill_quantity,
        )
        if result.status == "rejected":
            order = self.state_machine.reject(
                db,
                order=order,
                reason=result.reason or "rejected",
                idempotency_key=f"{idempotency_key}:match",
            )
        else:
            order.filled_quantity = result.fill_quantity
            to_status = "filled" if result.status == "filled" else "partial_filled"
            order = self.state_machine.transition(
                db,
                order=order,
                to_status=to_status,
                idempotency_key=f"{idempotency_key}:match",
            )
        return _to_read(order)

    def cancel(
        self,
        db: Session,
        *,
        order: TradingOrder,
        reason: str,
        idempotency_key: str,
    ) -> TradingOrderRead:
        order = self.state_machine.cancel(
            db,
            order=order,
            reason=reason,
            idempotency_key=idempotency_key,
        )
        return _to_read(order)
