from datetime import date
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Date,
    Index,
    Numeric,
    Sequence,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base
from app.models.common import TimestampMixin


class _FactorNumeric(Numeric):
    """Keep DuckDB factor values exact on both sides of the ORM boundary."""

    def bind_processor(self, dialect):
        if dialect.name == "duckdb":
            # Native binding drops positive Decimal exponents (e.g. 1E+12 becomes 1).
            # Let DuckDB parse decimal text directly into the fixed-point column.
            return lambda value: None if value is None else str(value)
        return super().bind_processor(dialect)

    def result_processor(self, dialect, coltype):
        if dialect.name == "duckdb":
            # The driver already returns Decimal. Numeric would round via float.
            return None
        return super().result_processor(dialect, coltype)


class FactorValue(TimestampMixin, Base):
    __tablename__ = "factor_value"
    __table_args__ = (
        UniqueConstraint("symbol", "trade_date", "factor_name", "factor_version"),
        Index("ix_factor_value_factor_date", "factor_name", "factor_version", "trade_date"),
        Index("ix_factor_value_symbol_factor_date", "symbol", "factor_name", "trade_date"),
        {"schema": "factor"},
    )

    id: Mapped[int] = mapped_column(
        BigInteger, Sequence("factor_factor_value_id_seq"),
        server_default=text("nextval('factor_factor_value_id_seq')"), primary_key=True
    )
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    factor_name: Mapped[str] = mapped_column(String(100), nullable=False)
    factor_version: Mapped[str] = mapped_column(String(50), nullable=False)
    value: Mapped[Decimal] = mapped_column(_FactorNumeric(24, 10), nullable=False)
    run_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
