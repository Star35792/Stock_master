from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Numeric,
    Sequence,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base
from app.models.common import TimestampMixin


class TradingCircuit(TimestampMixin, Base):
    """Global trading kill switch persisted in the trade schema.

    A single ``scope='global'`` row holds the halt state. When ``halted`` the
    paper execution pipeline refuses to create new approvals or execute pending
    ones until an operator manually clears the circuit. The daily-loss limit is
    a ratio in ``(0, 1]``; the circuit halts automatically when a single-day
    loss reaches it (see ``TradingCircuitService.check_daily_loss``).
    """

    __tablename__ = "trading_circuit"
    __table_args__ = (
        UniqueConstraint("scope", name="uq_trading_circuit_scope"),
        CheckConstraint("scope = 'global'", name="ck_trading_circuit_scope"),
        CheckConstraint(
            "status in ('armed', 'halted')",
            name="ck_trading_circuit_status",
        ),
        CheckConstraint(
            "halt_reason is null or halt_reason in ('manual', 'daily_loss_limit')",
            name="ck_trading_circuit_halt_reason",
        ),
        CheckConstraint(
            "daily_loss_ratio_limit > 0 and daily_loss_ratio_limit <= 1",
            name="ck_trading_circuit_daily_loss_limit",
        ),
        {"schema": "trade"},
    )

    id: Mapped[int] = mapped_column(
        BigInteger,
        Sequence("trade_trading_circuit_id_seq"),
        server_default=text("nextval('trade_trading_circuit_id_seq')"),
        primary_key=True,
    )
    scope: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    halt_reason: Mapped[str | None] = mapped_column(String(30), nullable=True)
    daily_loss_ratio_limit: Mapped[Decimal] = mapped_column(Numeric(18, 10), nullable=False)
    halted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cleared_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    halted_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    cleared_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    halt_idempotency_key: Mapped[str | None] = mapped_column(String(100), nullable=True)
    halt_request_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    clear_idempotency_key: Mapped[str | None] = mapped_column(String(100), nullable=True)
    clear_request_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    code_version: Mapped[str] = mapped_column(String(100), nullable=False)
