from datetime import date

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.database import history_writes, market_history as history
from app.models.market import AdjustmentFactor


class AdjustmentFactorRepository:
    def assign_release(
        self, db: Session, *, source_name: str, version: str, release_id: str
    ) -> None:
        """Publish a QFQ batch without copying a whole frozen series to change a label."""
        params = {"source_name": source_name, "version": version, "release_id": release_id}
        target = history_writes.target(db.connection(), history.ADJUSTMENT)
        scope = "adjust_type='qfq' AND source_name=:source_name AND version=:version"
        db.execute(text(f"UPDATE {target} SET release_id=:release_id WHERE {scope}"), params)
        if target == history.ADJUSTMENT:
            return
        db.execute(text(f"""
            INSERT INTO {history.LABELS}
            SELECT b.id, :release_id, b.updated_at FROM {history.effective(history.ADJUSTMENT)} b
            ANTI JOIN {history.MASKS} m
              ON m.relation_name='{history.ADJUSTMENT}' AND m.id=b.id
            WHERE {scope} AND b.release_id IS DISTINCT FROM :release_id
            ON CONFLICT (id) DO UPDATE SET release_id=excluded.release_id
        """), params)
        db.execute(text(f"""
            DELETE FROM {history.LABELS} l USING {history.base(history.ADJUSTMENT)} b
            WHERE b.id=l.id AND b.release_id IS NOT DISTINCT FROM l.release_id
              AND b.updated_at IS NOT DISTINCT FROM l.updated_at
        """))

    def list(
        self,
        db: Session,
        *,
        symbol: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        adjust_type: str | None = None,
        source_name: str | None = None,
        version: str | None = None,
        quality_status: str | None = None,
        limit: int = 1000,
        offset: int = 0,
    ) -> tuple[list[AdjustmentFactor], int]:
        filters = []
        if symbol:
            filters.append(AdjustmentFactor.symbol == symbol)
        if start_date:
            filters.append(AdjustmentFactor.trade_date >= start_date)
        if end_date:
            filters.append(AdjustmentFactor.trade_date <= end_date)
        if adjust_type:
            filters.append(AdjustmentFactor.adjust_type == adjust_type)
        if source_name:
            filters.append(AdjustmentFactor.source_name == source_name)
        if version:
            filters.append(AdjustmentFactor.version == version)
        if quality_status:
            filters.append(AdjustmentFactor.quality_status == quality_status)

        total = db.scalar(select(func.count()).select_from(AdjustmentFactor).where(*filters)) or 0
        items = list(
            db.scalars(
                select(AdjustmentFactor)
                .where(*filters)
                .order_by(
                    AdjustmentFactor.trade_date.desc(),
                    AdjustmentFactor.symbol,
                    AdjustmentFactor.adjust_type,
                    AdjustmentFactor.id.desc(),
                )
                .limit(limit)
                .offset(offset)
            )
        )
        return items, total
