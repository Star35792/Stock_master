"""Order-state machine service: idempotent lifecycle transitions with audit.

The service owns the ``trade.trading_order.status`` column and appends one
``trade.order_state_transition`` row per legal hop. It carries no matching logic;
the simulated or live broker decides the target state and calls :meth:`transition`.
"""

from datetime import UTC, datetime

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.database.transaction import idempotent_write
from app.models.trade import TradingOrder
from app.repositories.trade import (
    OrderStateTransitionRepository,
    TradingOrderRepository,
)
from app.services.snapshot_hashes import hash_payload
from app.trade.order_state import (
    ORDER_STATUS_CREATED,
    assert_cancellable,
    assert_transition,
)

VALID_VENUES = frozenset({"paper", "qmt", "ptrade", "easytrader"})
VALID_SIDES = frozenset({"buy", "sell"})
VALID_ORDER_TYPES = frozenset({"limit", "market"})


class OrderStateMachineConflict(ValueError):
    pass


class OrderStateMachineService:
    def __init__(
        self,
        *,
        order_repository: TradingOrderRepository | None = None,
        transition_repository: OrderStateTransitionRepository | None = None,
    ) -> None:
        self.order_repository = order_repository or TradingOrderRepository()
        self.transition_repository = (
            transition_repository or OrderStateTransitionRepository()
        )

    def create_order(
        self,
        db: Session,
        *,
        client_order_id: str,
        account_id: int,
        venue: str,
        symbol: str,
        side: str,
        order_type: str,
        order_quantity: int,
        trade_date,
        limit_price=None,
        idempotency_key: str,
        code_version: str | None = None,
    ) -> TradingOrder:
        self._validate_order(
            venue=venue,
            side=side,
            order_type=order_type,
            order_quantity=order_quantity,
            limit_price=limit_price,
        )
        request_hash = hash_payload(
            {
                "client_order_id": client_order_id,
                "account_id": account_id,
                "venue": venue,
                "symbol": symbol,
                "side": side,
                "order_type": order_type,
                "limit_price": str(limit_price) if limit_price is not None else None,
                "order_quantity": order_quantity,
                "trade_date": trade_date.isoformat(),
            }
        )
        existing = self.order_repository.get_by_client_order_id(
            db,
            client_order_id=client_order_id,
        )
        if existing is not None:
            self._replay_create(existing, request_hash=request_hash)
            return existing
        values = {
            "client_order_id": client_order_id,
            "account_id": account_id,
            "venue": venue,
            "symbol": symbol,
            "side": side,
            "order_type": order_type,
            "limit_price": limit_price,
            "order_quantity": order_quantity,
            "filled_quantity": 0,
            "status": ORDER_STATUS_CREATED,
            "trade_date": trade_date,
            "rejection_reason": None,
            "idempotency_key": idempotency_key,
            "request_hash": request_hash,
            "code_version": code_version or settings.app_code_version,
        }
        try:
            with idempotent_write(db):
                return self.order_repository.save(db, values=values)
        except IntegrityError:
            db.rollback()
            existing = self.order_repository.get_by_client_order_id(
                db,
                client_order_id=client_order_id,
            )
            if existing is None:
                raise
            self._replay_create(existing, request_hash=request_hash)
            return existing

    def transition(
        self,
        db: Session,
        *,
        order: TradingOrder,
        to_status: str,
        idempotency_key: str,
        reason: str | None = None,
    ) -> TradingOrder:
        from_status = order.status
        assert_transition(from_status, to_status)
        request_hash = hash_payload(
            {
                "order_id": order.id,
                "from_status": from_status,
                "to_status": to_status,
                "reason": reason,
            }
        )
        existing = self.transition_repository.get_by_idempotency(
            db,
            trading_order_id=order.id,
            to_status=to_status,
            idempotency_key=idempotency_key,
        )
        if existing is not None:
            self._replay_transition(existing, request_hash=request_hash)
            return order
        try:
            with idempotent_write(db):
                order.status = to_status
                if to_status == "rejected":
                    order.rejection_reason = reason
                self.transition_repository.save(
                    db,
                    values={
                        "trading_order_id": order.id,
                        "from_status": from_status,
                        "to_status": to_status,
                        "reason": reason,
                        "transitioned_at": datetime.now(UTC),
                        "idempotency_key": idempotency_key,
                        "request_hash": request_hash,
                    },
                )
        except IntegrityError:
            db.rollback()
            existing = self.transition_repository.get_by_idempotency(
                db,
                trading_order_id=order.id,
                to_status=to_status,
                idempotency_key=idempotency_key,
            )
            if existing is None:
                raise
            self._replay_transition(existing, request_hash=request_hash)
            refreshed = self.order_repository.get_by_id(db, order_id=order.id)
            return refreshed if refreshed is not None else order
        return order

    def submit(
        self,
        db: Session,
        *,
        order: TradingOrder,
        idempotency_key: str,
    ) -> TradingOrder:
        return self.transition(
            db,
            order=order,
            to_status="submitted",
            idempotency_key=idempotency_key,
        )

    def cancel(
        self,
        db: Session,
        *,
        order: TradingOrder,
        reason: str,
        idempotency_key: str,
    ) -> TradingOrder:
        assert_cancellable(order.status)
        return self.transition(
            db,
            order=order,
            to_status="cancelled",
            reason=reason,
            idempotency_key=idempotency_key,
        )

    def reject(
        self,
        db: Session,
        *,
        order: TradingOrder,
        reason: str,
        idempotency_key: str,
    ) -> TradingOrder:
        return self.transition(
            db,
            order=order,
            to_status="rejected",
            reason=reason,
            idempotency_key=idempotency_key,
        )

    @staticmethod
    def _validate_order(
        *,
        venue: str,
        side: str,
        order_type: str,
        order_quantity: int,
        limit_price,
    ) -> None:
        if venue not in VALID_VENUES:
            raise ValueError(f"venue must be one of {sorted(VALID_VENUES)}")
        if side not in VALID_SIDES:
            raise ValueError("side must be buy or sell")
        if order_type not in VALID_ORDER_TYPES:
            raise ValueError("order_type must be limit or market")
        if not isinstance(order_quantity, int) or order_quantity <= 0:
            raise ValueError("order_quantity must be a positive integer")
        if order_type == "limit" and (limit_price is None or limit_price <= 0):
            raise ValueError("limit orders require a positive limit_price")

    @staticmethod
    def _replay_create(existing: TradingOrder, *, request_hash: str) -> None:
        if existing.request_hash != request_hash:
            raise OrderStateMachineConflict(
                "client_order_id was already used with a different request"
            )

    @staticmethod
    def _replay_transition(existing, *, request_hash: str) -> None:
        if existing.request_hash != request_hash:
            raise OrderStateMachineConflict(
                "transition idempotency key was reused with a different request"
            )
