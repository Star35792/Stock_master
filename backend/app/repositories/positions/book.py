from sqlalchemy import delete as sa_delete, func, select
from sqlalchemy.orm import Session

from app.models.positions import PositionBook, PositionSourceSnapshot, PositionTrade


class PositionBookRepository:
    def list_books(self, db: Session) -> list[PositionBook]:
        return list(
            db.scalars(select(PositionBook).order_by(PositionBook.id))
        )

    def get_book(self, db: Session, *, book_id: int) -> PositionBook | None:
        return db.get(PositionBook, book_id)

    def get_book_by_name(self, db: Session, *, name: str) -> PositionBook | None:
        return db.scalar(select(PositionBook).where(PositionBook.name == name))

    def get_book_by_external_key(
        self, db: Session, *, external_key: str
    ) -> PositionBook | None:
        return db.scalar(
            select(PositionBook).where(PositionBook.external_key == external_key)
        )

    def count_trades(self, db: Session, *, book_id: int) -> int:
        return int(
            db.scalar(
                select(func.count(PositionTrade.id)).where(
                    PositionTrade.book_id == book_id
                )
            )
            or 0
        )

    def latest_security_names(self, db: Session, *, book_id: int) -> dict[str, str]:
        """流水里记录的证券名称，供 ``market.security`` 缺失的 ETF/逆回购兜底。"""

        rows = db.execute(
            select(PositionTrade.symbol, PositionTrade.security_name, PositionTrade.id)
            .where(
                PositionTrade.book_id == book_id,
                PositionTrade.security_name.is_not(None),
            )
            .order_by(PositionTrade.symbol, PositionTrade.id)
        ).all()
        names: dict[str, str] = {}
        for symbol, name, _ in rows:
            if name:
                names[symbol] = name
        return names

    def save_book(self, db: Session, *, book: PositionBook) -> PositionBook:
        db.add(book)
        db.flush()
        return book

    def list_trades(
        self,
        db: Session,
        *,
        book_id: int,
        symbol: str | None = None,
    ) -> list[PositionTrade]:
        filters = [PositionTrade.book_id == book_id]
        if symbol is not None:
            filters.append(PositionTrade.symbol == symbol)
        return list(
            db.scalars(
                select(PositionTrade)
                .where(*filters)
                .order_by(PositionTrade.trade_date, PositionTrade.id)
            )
        )

    def get_trade(self, db: Session, *, book_id: int, trade_id: int) -> PositionTrade | None:
        return db.scalar(
            select(PositionTrade).where(
                PositionTrade.book_id == book_id,
                PositionTrade.id == trade_id,
            )
        )

    def get_trade_by_idempotency_key(
        self, db: Session, *, idempotency_key: str
    ) -> PositionTrade | None:
        return db.scalar(
            select(PositionTrade).where(PositionTrade.idempotency_key == idempotency_key)
        )

    def save_trade(self, db: Session, *, trade: PositionTrade) -> PositionTrade:
        db.add(trade)
        db.flush()
        return trade

    def delete_trade(self, db: Session, *, trade: PositionTrade) -> None:
        db.execute(sa_delete(PositionTrade).where(PositionTrade.id == trade.id))
        db.flush()


class PositionSourceSnapshotRepository:
    """外部账本持仓快照：只做交叉校验与名称兜底，不参与本地估值。"""

    def upsert_many(
        self, db: Session, *, snapshots: list[PositionSourceSnapshot]
    ) -> tuple[int, int]:
        """按 ``(book_id, source_account_id, snapshot_date, symbol)`` 幂等写入。"""

        inserted = 0
        updated = 0
        for snapshot in snapshots:
            existing = db.scalar(
                select(PositionSourceSnapshot).where(
                    PositionSourceSnapshot.book_id == snapshot.book_id,
                    PositionSourceSnapshot.source_account_id
                    == snapshot.source_account_id,
                    PositionSourceSnapshot.snapshot_date == snapshot.snapshot_date,
                    PositionSourceSnapshot.symbol == snapshot.symbol,
                )
            )
            if existing is None:
                db.add(snapshot)
                inserted += 1
                continue
            if existing.row_hash == snapshot.row_hash:
                continue
            existing.quantity = snapshot.quantity
            existing.average_cost_quants = snapshot.average_cost_quants
            existing.reported_market_value_quants = snapshot.reported_market_value_quants
            existing.security_name = snapshot.security_name
            existing.currency = snapshot.currency
            existing.row_hash = snapshot.row_hash
            updated += 1
        db.flush()
        return inserted, updated

    def latest_symbol_names(self, db: Session, *, book_id: int) -> dict[str, str]:
        """每个标的最新一条快照里的名称，供缺失主数据的 ETF/逆回购兜底显示。"""

        rows = db.execute(
            select(
                PositionSourceSnapshot.symbol,
                PositionSourceSnapshot.security_name,
                PositionSourceSnapshot.snapshot_date,
            )
            .where(
                PositionSourceSnapshot.book_id == book_id,
                PositionSourceSnapshot.security_name.is_not(None),
            )
            .order_by(
                PositionSourceSnapshot.symbol,
                PositionSourceSnapshot.snapshot_date,
            )
        ).all()
        names: dict[str, str] = {}
        for symbol, name, _ in rows:
            names[symbol] = name
        return names

    def latest_snapshot_rows(
        self, db: Session, *, book_id: int
    ) -> list[PositionSourceSnapshot]:
        latest_date = db.scalar(
            select(func.max(PositionSourceSnapshot.snapshot_date)).where(
                PositionSourceSnapshot.book_id == book_id
            )
        )
        if latest_date is None:
            return []
        return list(
            db.scalars(
                select(PositionSourceSnapshot)
                .where(
                    PositionSourceSnapshot.book_id == book_id,
                    PositionSourceSnapshot.snapshot_date == latest_date,
                )
                .order_by(PositionSourceSnapshot.symbol)
            )
        )
