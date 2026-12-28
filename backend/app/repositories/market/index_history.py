"""Narrow, insert-only access to research index series and market controls."""

from datetime import date

from sqlalchemy import Numeric, String, bindparam, cast, insert, select
from sqlalchemy.orm import Session

from app.models.market import AlternativeDataSnapshot as Snapshot, DailyBar, TradingCalendar


def open_dates(db: Session, exchange: str, first: date, last: date) -> list[date]:
    return list(db.scalars(
        select(TradingCalendar.trade_date).where(
            TradingCalendar.exchange == exchange,
            TradingCalendar.is_open.is_(True),
            TradingCalendar.trade_date.between(first, last),
        ).order_by(TradingCalendar.trade_date)
    ))


def price_history(db: Session, symbol: str, first: date, last: date):
    return db.execute(
        select(
            DailyBar.trade_date, cast(DailyBar.close, String), DailyBar.security_type,
            DailyBar.quality_status, DailyBar.is_suspect, DailyBar.is_suspended,
            DailyBar.selected_raw_id, DailyBar.source_name,
        ).where(
            DailyBar.symbol == symbol, DailyBar.adjust_type == "none",
            DailyBar.trade_date.between(first, last),
        ).order_by(DailyBar.trade_date)
    ).all()


def dataset_history(db: Session, dataset: str):
    # Read the entire namespace. A different source, item or out-of-range row
    # must be visible to the caller even if the requested dates look complete.
    return db.execute(
        select(
            Snapshot.snapshot_date, Snapshot.source_name, Snapshot.item_key,
            Snapshot.symbol, Snapshot.rank, cast(Snapshot.value, String),
            cast(Snapshot.attributes, String),
        ).where(Snapshot.dataset == dataset).order_by(Snapshot.snapshot_date, Snapshot.item_key)
    ).all()


def insert_levels(db: Session, records: list[dict]) -> None:
    # Numeric bind processors can convert Decimal to float. Bind a fixed-point
    # string, then let DuckDB perform a decimal cast in the insert itself.
    db.execute(
        insert(Snapshot).values(value=cast(bindparam("level_text", type_=String), Numeric(30, 10))),
        records, execution_options={"dml_strategy": "raw"},
    )
