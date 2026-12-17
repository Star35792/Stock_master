from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    Index,
    Integer,
    Numeric,
    Sequence,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base
from app.models.common import TimestampMixin

VENUE_VALUES = ("paper", "qmt", "ptrade", "easytrader")
SIDE_VALUES = ("buy", "sell")
ORDER_TYPE_VALUES = ("limit", "market")
ORDER_STATUS_VALUES = (
    "created",
    "submitted",
    "partial_filled",
    "filled",
    "cancelled",
    "rejected",
)


class TradingOrder(TimestampMixin, Base):
    """Generic OMS order shared by the simulated and live broker paths.

    ``venue`` partitions simulated from live orders in storage; live venues can
    only be created when the live gate is open. ``client_order_id`` is the
    unique idempotency key. ``filled_quantity`` is maintained by the order-state
    machine as fills arrive; ``status`` is one of the six lifecycle states.
    """

    __tablename__ = "trading_order"
    __table_args__ = (
        UniqueConstraint("client_order_id", name="uq_trading_order_client_order_id"),
        Index("ix_trading_order_account_date", "account_id", "trade_date"),
        Index("ix_trading_order_venue_status", "venue", "status"),
        CheckConstraint(
            "venue in ('paper', 'qmt', 'ptrade', 'easytrader')",
            name="ck_trading_order_venue",
        ),
        CheckConstraint(
            "side in ('buy', 'sell')",
            name="ck_trading_order_side",
        ),
        CheckConstraint(
            "order_type in ('limit', 'market')",
            name="ck_trading_order_order_type",
        ),
        CheckConstraint(
            "status in ('created', 'submitted', 'partial_filled', 'filled', "
            "'cancelled', 'rejected')",
            name="ck_trading_order_status",
        ),
        CheckConstraint(
            "filled_quantity >= 0 and filled_quantity <= order_quantity",
            name="ck_trading_order_filled_quantity",
        ),
        {"schema": "trade"},
    )

    id: Mapped[int] = mapped_column(
        BigInteger,
        Sequence("trade_trading_order_id_seq"),
        server_default=text("nextval('trade_trading_order_id_seq')"),
        primary_key=True,
    )
    client_order_id: Mapped[str] = mapped_column(String(100), nullable=False)
    account_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    venue: Mapped[str] = mapped_column(String(20), nullable=False)
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    side: Mapped[str] = mapped_column(String(10), nullable=False)
    order_type: Mapped[str] = mapped_column(String(10), nullable=False)
    limit_price: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    order_quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    filled_quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    rejection_reason: Mapped[str | None] = mapped_column(String(100), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(100), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    code_version: Mapped[str] = mapped_column(String(100), nullable=False)


class OrderStateTransition(TimestampMixin, Base):
    """Append-only audit trail of order-state changes.

    Each row records one legal ``from_status -> to_status`` hop. The unique
    constraint ``(trading_order_id, to_status, idempotency_key)`` makes a repeat
    submission replay instead of writing a second transition row.
    """

    __tablename__ = "order_state_transition"
    __table_args__ = (
        UniqueConstraint(
            "trading_order_id",
            "to_status",
            "idempotency_key",
            name="uq_order_state_transition_idempotency",
        ),
        Index("ix_order_state_transition_order", "trading_order_id"),
        {"schema": "trade"},
    )

    id: Mapped[int] = mapped_column(
        BigInteger,
        Sequence("trade_order_state_transition_id_seq"),
        server_default=text("nextval('trade_order_state_transition_id_seq')"),
        primary_key=True,
    )
    trading_order_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    from_status: Mapped[str] = mapped_column(String(20), nullable=False)
    to_status: Mapped[str] = mapped_column(String(20), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(100), nullable=True)
    transitioned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(100), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
