"""Raw-only lifecycle audit inputs and immutable per-request receipts."""

from datetime import date, datetime
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.raw import ImportBatch, RawVendorSnapshot
from app.repositories.raw.daily_bar_import import RawDailyBarImportRepository

DATASET = "delist_history_probe"


def evidence(db: Session, dataset: str, *, ids: tuple[int, ...] | None = None):
    stmt = (
        select(RawVendorSnapshot, ImportBatch)
        .join(ImportBatch, ImportBatch.id == RawVendorSnapshot.batch_id)
        .where(RawVendorSnapshot.dataset == dataset)
        .order_by(RawVendorSnapshot.id.desc())
    )
    if ids is not None:
        stmt = stmt.where(RawVendorSnapshot.id.in_(ids))
    return db.execute(stmt).all()


def save_probe(
    db: Session,
    *,
    payload: dict,
    digest: str,
    observed: datetime,
    error: str | None,
) -> int:
    request = payload["request"]
    end = date.fromisoformat(request["params"]["end_date"])
    existing = db.scalar(
        select(RawVendorSnapshot.id).where(
            RawVendorSnapshot.source_name == "tushare",
            RawVendorSnapshot.dataset == DATASET,
            RawVendorSnapshot.snapshot_date == end,
            RawVendorSnapshot.row_hash == digest,
        )
    )
    if existing is not None:
        return existing
    repo = RawDailyBarImportRepository()
    batch = repo.create_batch(
        db,
        batch_no=f"delist_probe_{uuid4().hex}",
        source_name="tushare",
        source_type="api",
        dataset=DATASET,
        request_params={
            **request,
            "observed_at_utc": observed.isoformat(),
            "response_sha256": digest,
            "publication_scope": "raw_only",
            "pit_verified": False,
        },
    )
    snapshot = RawVendorSnapshot(
        batch_id=batch.id,
        source_name="tushare",
        dataset=DATASET,
        snapshot_date=end,
        raw_payload=payload,
        row_hash=digest,
    )
    db.add(snapshot)
    rows = payload["response"].get("items")
    n = len(rows) if isinstance(rows, list) else 0
    repo.finish_batch(
        db,
        batch,
        status="failed" if error else "success",
        row_count=n,
        accepted_count=0 if error else n,
        rejected_count=n if error else 0,
        error_message=error,
    )
    db.flush()
    return snapshot.id
