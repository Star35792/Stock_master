from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.trade import OrderStateTransition, TradingOrder


class TradingOrderRepository:
    def get_by_id(self, db: Session, *, order_id: int) -> TradingOrder | None:
        return db.get(TradingOrder, order_id)

    def get_by_client_order_id(
        self,
        db: Session,
        *,
        client_order_id: str,
    ) -> TradingOrder | None:
        return db.scalar(
            select(TradingOrder).where(
                TradingOrder.client_order_id == client_order_id,
            )
        )

    def save(self, db: Session, *, values: dict) -> TradingOrder:
        order = TradingOrder(**values)
        db.add(order)
        db.flush()
        return order


class OrderStateTransitionRepository:
    def save(self, db: Session, *, values: dict) -> OrderStateTransition:
        transition = OrderStateTransition(**values)
        db.add(transition)
        db.flush()
        return transition

    def get_by_idempotency(
        self,
        db: Session,
        *,
        trading_order_id: int,
        to_status: str,
        idempotency_key: str,
    ) -> OrderStateTransition | None:
        return db.scalar(
            select(OrderStateTransition).where(
                OrderStateTransition.trading_order_id == trading_order_id,
                OrderStateTransition.to_status == to_status,
                OrderStateTransition.idempotency_key == idempotency_key,
            )
        )

    def list_by_order(
        self,
        db: Session,
        *,
        trading_order_id: int,
    ) -> list[OrderStateTransition]:
        return list(
            db.scalars(
                select(OrderStateTransition)
                .where(OrderStateTransition.trading_order_id == trading_order_id)
                .order_by(OrderStateTransition.id)
            )
        )
