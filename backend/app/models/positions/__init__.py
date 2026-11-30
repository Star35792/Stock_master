"""Real-position ledger models (standalone SQLite storage).

This ledger is a manually kept record of actual holdings bought through an
external brokerage terminal. It never connects to a broker and never
generates orders; it only records facts the user enters by hand.

Money columns use integer minor units of 0.0001 CNY (``*_quants``), matching
``MONEY_QUANTUM`` used across the DuckDB domains. SQLite has no exact
DECIMAL type, so floats are off-limits for these columns by project rule.
"""

from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.positions_base import PositionsBase
from app.models.common import TimestampMixin

#: 手工记账账本；其余取值表示由某个外部账本来源托管（当前只有同花顺投资账本）。
MANUAL_SOURCE = "manual"


class PositionBook(TimestampMixin, PositionsBase):
    __tablename__ = "position_book"
    __table_args__ = (
        UniqueConstraint("name", name="uq_position_book_name"),
        CheckConstraint("cash_quants >= 0", name="ck_position_book_cash_non_negative"),
        Index("uq_position_book_external_key", "external_key", unique=True),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    cash_quants: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    note: Mapped[str | None] = mapped_column(String(200))
    #: ``manual`` = 本机手工记账；其它值 = 由该来源托管，同步会覆盖流水与现金。
    source_name: Mapped[str] = mapped_column(
        String(40), nullable=False, server_default=text(f"'{MANUAL_SOURCE}'")
    )
    #: 来源侧的账本标识（托管账本才有），用于把同一来源绑定到固定账本。
    external_key: Mapped[str | None] = mapped_column(String(100))
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PositionTrade(TimestampMixin, PositionsBase):
    __tablename__ = "position_trade"
    __table_args__ = (
        CheckConstraint(
            "side in ('buy', 'sell', 'transfer_in')", name="ck_position_trade_side"
        ),
        CheckConstraint("quantity > 0", name="ck_position_trade_quantity_positive"),
        CheckConstraint("price_quants >= 0", name="ck_position_trade_price_positive"),
        CheckConstraint("fee_quants >= 0", name="ck_position_trade_fee_non_negative"),
        Index("ix_position_trade_book_date", "book_id", "trade_date"),
        Index("uq_position_trade_idempotency_key", "idempotency_key", unique=True),
        Index("ix_position_trade_source", "source_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    book_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("position_book.id"), nullable=False
    )
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    #: 来源账本给的证券名称；ETF/逆回购不在 market.security 里，用它兜底显示。
    security_name: Mapped[str | None] = mapped_column(String(100))
    #: ``buy`` / ``sell`` 为真实成交；``transfer_in`` 是份额折算或转托管流入，
    #: 只增加数量、不带成本（总成本不变，摊薄每股成本）。
    side: Mapped[str] = mapped_column(String(10), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    price_quants: Mapped[int] = mapped_column(BigInteger, nullable=False)
    fee_quants: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    note: Mapped[str | None] = mapped_column(Text)
    idempotency_key: Mapped[str] = mapped_column(String(100), nullable=False)
    source_name: Mapped[str] = mapped_column(
        String(40), nullable=False, server_default=text(f"'{MANUAL_SOURCE}'")
    )


class PositionSourceSnapshot(TimestampMixin, PositionsBase):
    """外部账本当日报送的持仓事实，只用于交叉校验，不参与本地估值。

    这里保存来源自己报告的均价与市值（``reported_market_value_quants``），
    它们是**来源事实**而不是本平台的估值结果；平台的持仓市值仍由
    ``market.daily_bar`` 可信价格现算。
    """

    __tablename__ = "position_source_snapshot"
    __table_args__ = (
        UniqueConstraint(
            "book_id",
            "source_account_id",
            "snapshot_date",
            "symbol",
            name="uq_position_source_snapshot_key",
        ),
        Index("ix_position_source_snapshot_book_date", "book_id", "snapshot_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    book_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("position_book.id"), nullable=False
    )
    source_name: Mapped[str] = mapped_column(String(40), nullable=False)
    source_account_id: Mapped[str] = mapped_column(String(40), nullable=False)
    snapshot_date: Mapped[date] = mapped_column(Date, nullable=False)
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    security_name: Mapped[str | None] = mapped_column(String(100))
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    average_cost_quants: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    reported_market_value_quants: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    currency: Mapped[str] = mapped_column(
        String(8), nullable=False, server_default=text("'CNY'")
    )
    row_hash: Mapped[str] = mapped_column(String(64), nullable=False)

