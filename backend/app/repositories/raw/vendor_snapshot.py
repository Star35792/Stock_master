from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.raw import ImportBatch, RawVendorSnapshot


@dataclass(frozen=True)
class CapturedVendorSnapshot:
    snapshot_id: int
    batch_id: int
    inserted: bool


class RawVendorSnapshotRepository:
    def page_captures(self, db: Session, *, source: str, dataset: str, end_date):
        """Committed evidence may belong to a sweep interrupted before its final gates."""
        return db.execute(
            select(ImportBatch, RawVendorSnapshot)
            .join(RawVendorSnapshot, RawVendorSnapshot.batch_id == ImportBatch.id)
            .where(
                ImportBatch.dataset == dataset, ImportBatch.source_name == source,
                ImportBatch.source_type == "api", ImportBatch.status.in_(("running", "success")),
                RawVendorSnapshot.dataset == dataset, RawVendorSnapshot.source_name == source,
                RawVendorSnapshot.snapshot_date == end_date,
            )
            .order_by(RawVendorSnapshot.id)
        ).all()

    def successful_captures(self, db: Session, *, source: str, dataset: str):
        """Return every successful batch, including any missing or extra receipts."""
        return db.execute(
            select(ImportBatch, RawVendorSnapshot)
            .outerjoin(RawVendorSnapshot, RawVendorSnapshot.batch_id == ImportBatch.id)
            .where(
                ImportBatch.source_name == source,
                ImportBatch.dataset == dataset,
                ImportBatch.status == "success",
            )
            .order_by(ImportBatch.id)
        ).all()

    def get_capture_references(
        self, db: Session, *, batch_id: int, snapshot_id: int
    ) -> tuple[ImportBatch | None, RawVendorSnapshot | None]:
        return db.get(ImportBatch, batch_id), db.get(RawVendorSnapshot, snapshot_id)

    def add_if_changed(
        self, db: Session, snapshot: RawVendorSnapshot,
    ) -> CapturedVendorSnapshot:
        """Retain one immutable version per source/business day/content hash."""
        existing = db.scalar(
            select(RawVendorSnapshot)
            .where(
                RawVendorSnapshot.source_name == snapshot.source_name,
                RawVendorSnapshot.dataset == snapshot.dataset,
                RawVendorSnapshot.snapshot_date == snapshot.snapshot_date,
                RawVendorSnapshot.row_hash == snapshot.row_hash,
            )
            .order_by(RawVendorSnapshot.id)
            .limit(1)
        )
        if existing is not None:
            return CapturedVendorSnapshot(existing.id, existing.batch_id, False)
        db.add(snapshot)
        db.flush()
        return CapturedVendorSnapshot(snapshot.id, snapshot.batch_id, True)
