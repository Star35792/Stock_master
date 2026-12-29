from datetime import date
from decimal import Decimal
from itertools import batched
from typing import Any

from sqlalchemy import ARRAY, MetaData, delete, func, literal, select, text
from sqlalchemy.dialects.postgresql import Insert, insert
from sqlalchemy.orm import Session

from app.database.control_archive import FACTOR, write_table
from app.models.factor import FactorValue

_HOT = FactorValue.__table__.to_metadata(MetaData(), name="factor_value_hot")

_CONFLICT_COLUMNS = (
    FactorValue.symbol,
    FactorValue.trade_date,
    FactorValue.factor_name,
    FactorValue.factor_version,
)
_VALUE_COLUMNS = (*_CONFLICT_COLUMNS, FactorValue.value, FactorValue.run_id)


def _mask(db: Session, ids: list[int]) -> None:
    if ids:
        db.execute(
            text("INSERT INTO control_archive.masked_factor SELECT unnest(:ids)"),
            {"ids": ids},
        )


def _promote(db: Session, rows: tuple[dict[str, Any], ...]) -> None:
    """Move matching cold keys into this transaction before the normal upsert.

    Keep the original id and timestamps. The read view anti-joins only masked
    ids, so day-to-day appends never force a hash join against the whole hot table.
    """
    days = [row["trade_date"] for row in rows]
    ids = db.scalars(text("""
        INSERT INTO factor.factor_value_hot BY NAME
        SELECT * FROM control_archive.visible_factor
        SEMI JOIN (
            SELECT unnest(:symbols) AS symbol, unnest(:days) AS trade_date,
                   unnest(:names) AS factor_name, unnest(:versions) AS factor_version
        ) USING (symbol, trade_date, factor_name, factor_version)
        WHERE trade_date BETWEEN :lo AND :hi AND factor_name IN :names_filter
        RETURNING id
    """), {
        "symbols": [row["symbol"] for row in rows],
        "days": days,
        "names": [row["factor_name"] for row in rows],
        "versions": [row["factor_version"] for row in rows],
        "lo": min(days),
        "hi": max(days),
        "names_filter": sorted({row["factor_name"] for row in rows}),
    }).all()
    _mask(db, list(ids))


def delete_factor_values(
    db: Session, *, run_id: int | None = None, names: tuple[str, ...] | None = None
) -> None:
    """Invalidate both layers atomically, including previously promoted rows."""
    if (run_id is None) == (names is None):
        raise ValueError("specify either a run or factor names")
    if write_table(db.connection(), FACTOR) == FACTOR:
        predicate = FactorValue.run_id == run_id if names is None else FactorValue.factor_name.in_(
            names
        )
        db.execute(delete(FactorValue).where(predicate))
        return
    condition = "run_id = :run" if names is None else "factor_name IN :names"
    params = {"run": run_id} if names is None else {"names": list(names)}
    db.execute(text(
        "INSERT INTO control_archive.masked_factor "
        f"SELECT id FROM control_archive.visible_factor WHERE {condition}"
    ), params)
    db.execute(text(f"DELETE FROM factor.factor_value_hot WHERE {condition}"), params)


class FactorValueRepository:
    def list_for_cross_section(
        self,
        db: Session,
        *,
        factor_name: str,
        factor_version: str,
        start_date: date,
        end_date: date,
        limit: int | None = None,
    ) -> list[FactorValue]:
        statement = (
            select(FactorValue)
            .where(
                FactorValue.factor_name == factor_name,
                FactorValue.factor_version == factor_version,
                FactorValue.trade_date >= start_date,
                FactorValue.trade_date <= end_date,
            )
            .order_by(FactorValue.trade_date, FactorValue.symbol)
        )
        if limit is not None:
            if limit < 1:
                raise ValueError("factor read limit must be positive")
            statement = statement.limit(limit)
        return list(
            db.scalars(statement)
        )

    def upsert_value(
        self,
        db: Session,
        *,
        symbol: str,
        trade_date: date,
        factor_name: str,
        factor_version: str,
        value: Decimal,
        run_id: int,
    ) -> None:
        row = {
            "symbol": symbol,
            "trade_date": trade_date,
            "factor_name": factor_name,
            "factor_version": factor_version,
            "value": value,
            "run_id": run_id,
        }
        self.upsert_values(db, [row])

    @staticmethod
    def _execute_upsert(db: Session, statement: Insert) -> None:
        statement = statement.on_conflict_do_update(
            index_elements=[column.key for column in _CONFLICT_COLUMNS],
            set_={
                "value": statement.excluded.value,
                "run_id": statement.excluded.run_id,
            },
        )
        db.execute(statement)

    def upsert_values(
        self,
        db: Session,
        rows: list[dict[str, Any]],
        *,
        batch_size: int = 5000,
    ) -> int:
        """按业务键保留最后一条，分批写入当前事务，返回唯一键数量。"""

        if not rows:
            return 0
        deduped = {
            (
                row["symbol"],
                row["trade_date"],
                row["factor_name"],
                row["factor_version"],
            ): row
            for row in rows
        }
        archived = write_table(db.connection(), FACTOR) != FACTOR
        target = _HOT if archived else FactorValue.__table__
        for chunk in batched(deduped.values(), batch_size, strict=False):
            if archived:
                _promote(db, chunk)
            # DuckDB 按位置并排展开等长数组。每列只绑定一次，沿用列的绑定处理器，
            # 包括因子值的精确十进制转换。
            arrays = (
                literal([row[column.key] for row in chunk], type_=ARRAY(column.type))
                for column in _VALUE_COLUMNS
            )
            source = select(*(func.unnest(array) for array in arrays))
            columns = [column.key for column in _VALUE_COLUMNS]
            self._execute_upsert(db, insert(target).from_select(columns, source))
        return len(deduped)

    def list(
        self,
        db: Session,
        *,
        factor_name: str | None = None,
        factor_version: str | None = None,
        symbol: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        limit: int = 1000,
        offset: int = 0,
    ) -> tuple[list[FactorValue], int]:
        filters = []
        if factor_name:
            filters.append(FactorValue.factor_name == factor_name)
        if factor_version:
            filters.append(FactorValue.factor_version == factor_version)
        if symbol:
            filters.append(FactorValue.symbol == symbol)
        if start_date:
            filters.append(FactorValue.trade_date >= start_date)
        if end_date:
            filters.append(FactorValue.trade_date <= end_date)

        total = db.scalar(select(func.count()).select_from(FactorValue).where(*filters)) or 0
        items = list(
            db.scalars(
                select(FactorValue)
                .where(*filters)
                .order_by(FactorValue.trade_date, FactorValue.symbol, FactorValue.factor_name)
                .limit(limit)
                .offset(offset)
            )
        )
        return items, total
