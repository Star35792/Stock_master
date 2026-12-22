"""Raw-only lifecycle audit inputs and immutable per-request receipts."""

from datetime import date, datetime
from uuid import uuid4

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.models.raw import ImportBatch, RawVendorSnapshot
from app.repositories.raw.daily_bar_import import RawDailyBarImportRepository

DATASET = "delist_history_probe"
BAO_DATASET = "stock_execution_evidence"


def _evidence():
    return (
        select(RawVendorSnapshot, ImportBatch)
        .join(ImportBatch, ImportBatch.id == RawVendorSnapshot.batch_id)
        .order_by(RawVendorSnapshot.id.desc())
    )


def evidence(db: Session, dataset: str, *, ids: tuple[int, ...]):
    stmt = _evidence().where(RawVendorSnapshot.dataset == dataset, RawVendorSnapshot.id.in_(ids))
    return db.execute(stmt).all()


def window_evidence(db: Session, windows: dict[str, tuple[date, date]]):
    """Select whole request keys, never a cross product of symbols and dates."""
    if not windows:
        return []
    snapshot = RawVendorSnapshot
    ends = {end for _, end in windows.values()}
    # Narrow IDs using small columns first. Keep a mismatched snapshot date visible
    # for verification if the batch still identifies the requested end date.
    candidates = (
        select(snapshot.id)
        .join(ImportBatch, ImportBatch.id == snapshot.batch_id)
        .where(
            snapshot.dataset.in_((DATASET, BAO_DATASET)),
            or_(
                snapshot.snapshot_date.in_(ends),
                func.json_extract_string(ImportBatch.request_params, "$.params.end_date").in_(
                    [d.strftime("%Y%m%d") for d in ends]
                ),
                func.json_extract_string(ImportBatch.request_params, "$.end_date").in_(
                    [str(d) for d in ends]
                ),
            ),
        )
    )
    # DuckDB extracts all paths from a payload in a single JSON parse.
    ts_keys = [
        [symbol, start.strftime("%Y%m%d"), end.strftime("%Y%m%d")]
        for symbol, (start, end) in windows.items()
    ]
    bao_keys = [[symbol, str(start), str(end), "d"] for symbol, (start, end) in windows.items()]
    ts_paths = ["$.request.params." + key for key in ("ts_code", "start_date", "end_date")]
    bao_paths = ["$.request." + key for key in ("symbol", "start_date", "end_date", "frequency")]
    stmt = _evidence().where(
        snapshot.id.in_(candidates),
        or_(
            and_(
                snapshot.dataset == DATASET,
                func.list_contains(
                    ts_keys, func.json_extract_string(snapshot.raw_payload, ts_paths)
                ),
            ),
            and_(
                snapshot.dataset == BAO_DATASET,
                snapshot.source_name == "baostock",
                ImportBatch.status == "success",
                func.list_contains(
                    bao_keys, func.json_extract_string(snapshot.raw_payload, bao_paths)
                ),
            ),
        ),
    )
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
