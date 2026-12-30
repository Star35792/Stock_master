"""Twelve annual index receipts, each committed to raw before offline publication."""

from base64 import b64decode
from datetime import UTC, datetime
from hashlib import sha256
from itertools import groupby
from uuid import uuid4

from sqlalchemy.orm import Session

from app.data_sources import csi_dividend as source
from app.models.raw import ImportBatch, RawVendorSnapshot
from app.repositories.raw import RawDailyBarImportRepository, RawVendorSnapshotRepository
from app.services import csi_dividend_history as history
from app.services.csi300_history import SOURCE, canonical, decode

RAW = "csindex_dividend_performance_v1"
# SHA-256 of the uncompressed HTTP bodies in (000922, H00922) order. Any revision
# is retained in raw as a failure and needs a separate evidence review.
BODY_SHA = {
    2021: (
        "b5cbe212db352cd959fd145d9c8689efbbb5a7f9ab069e74163c66d38216d9ec",
        "2a35bd9de393fae5b754e42e42fc2dcebe5f834d7eba48a7cb53cb886815faee",
    ),
    2022: (
        "f9750d8ca6ad74879f1891165b0484d3901997bfba836eadb62428224b1ee4cd",
        "266f38485d97c6b01a290529783af34b9ae94b93d7174733ea7ef1a1705a0629",
    ),
    2023: (
        "504480d9bbdc9523b667238ee7afbeace77d555c4a90e452d4d10c82142e8903",
        "024c59b005b6f16405e5706281beefd5e2241624f7433fcbd74d765ac1b2088e",
    ),
    2024: (
        "b71c8da23ec4e7446ba0cc8ceb41ee76f788e7bb451d7419a230b5aaddec2b86",
        "98c099fae8075e368041930b6637b4640af315b58dd27c940b3f8c3104186e72",
    ),
    2025: (
        "13247984dd6958f5ffbfc7c7ba3719c12df153ea6d63ac06a3596105ed328728",
        "1b09a81ad09e97ea998fcd6b9949bc6a063e18111cdd28acc49a37fc73d68048",
    ),
    2026: (
        "59eccb30a2cab90e540f10802beb1ba462610964d22aaefc7366556eec61cb40",
        "aa30c801b2d849e25158b788e97c6aa714a2d93d75a7e52e510b60708e2dffe5",
    ),
}


def schedule(days):
    plan = {}
    for year, dates in groupby(days, key=lambda d: d.year):
        window = list(dates)
        for code, digest in zip((history.PRICE, history.CODE), BODY_SHA[year], strict=True):
            request = dict(
                endpoint=source.ENDPOINT,
                indexCode=code,
                startDate=window[0].strftime("%Y%m%d"),
                endDate=window[-1].strftime("%Y%m%d"),
            )
            plan[year, code] = request, window, digest
    if len(plan) != len(BODY_SHA) * 2:
        raise ValueError("incomplete CSI dividend schedule")
    return plan


def _decode(response, window, digest):
    body = b64decode(response["body_base64"], validate=True)
    if (
        response["status"] != 200
        or response["truncated"] is not False
        or not 0 < len(body) <= source.MAX_BYTES
        or response["body_sha256"] != digest
        or sha256(body).hexdigest() != digest
    ):
        raise ValueError("unexpected CSI dividend response or revision")
    payload = decode(body.decode("utf8"))
    if (
        payload.get("code") != "200"
        or payload.get("success") is not True
        or not isinstance(payload.get("data"), list)
        or [r["tradeDate"] for r in payload["data"]] != [d.strftime("%Y%m%d") for d in window]
    ):
        raise ValueError("invalid CSI dividend dates or status")
    return payload["data"]


def _ref(batch, snap, envelope, inserted):
    return dict(
        snapshot_id=snap,
        origin_batch_id=batch,
        inserted=inserted,
        sha256=sha256(envelope).hexdigest(),
        bytes=len(envelope),
    )


def _saved(db, plan):
    receipts = {}
    for batch, snap in RawVendorSnapshotRepository().successful_captures(
        db,
        source=SOURCE,
        dataset=RAW,
    ):
        if (
            not snap
            or snap.source_name != SOURCE
            or snap.dataset != RAW
            or batch.error_message
            or batch.source_type != "api"
            or batch.id <= 0
            or snap.id <= 0
            or not batch.finished_at
            or (batch.row_count, batch.accepted_count, batch.rejected_count) != (1, 1, 0)
        ):
            raise ValueError("invalid CSI dividend receipt")
        params, envelope = batch.request_params, snap.raw_payload
        seen = params["observed_at_utc"]
        start = datetime.fromisoformat(params["started_at_utc"])
        received = datetime.fromisoformat(seen)
        ref = _ref(batch.id, snap.id, canonical(envelope), True)
        key = snap.snapshot_date.year, envelope["request"]["indexCode"]
        if key not in plan or key in receipts:
            raise ValueError("duplicate or unexpected CSI dividend receipt")
        req, dates, digest = plan[key]
        if (
            not start.tzinfo
            or not received.tzinfo
            or not start <= batch.started_at <= received <= batch.finished_at
            or not dates[-1] == snap.snapshot_date < received.astimezone(UTC).date()
            or params["scope"] != "raw_only"
            or params["market_published"] is not False
            or params["pit_verified"] is not False
            or params["request"] != req
            or canonical(params["raw_snapshot_refs"]) != canonical([ref])
            or snap.row_hash != ref["sha256"]
            or set(envelope) != {"request", "response"}
            or envelope["request"] != req
        ):
            raise ValueError("invalid CSI dividend lineage")
        pin = batch.id, snap.id, snap.row_hash, seen
        receipts[key] = pin, _decode(envelope["response"], dates, digest)
    return receipts


def _capture(db, req, dates, digest):
    repo = RawDailyBarImportRepository()
    params = dict(
        request=req,
        scope="raw_only",
        pit_verified=False,
        market_published=False,
        started_at_utc=datetime.now(UTC).isoformat(),
    )
    batch = repo.create_batch(
        db,
        batch_no=f"csi_dividend_{uuid4().hex}",
        source_name=SOURCE,
        source_type="api",
        dataset=RAW,
        request_params=params,
    )
    batch_id = batch.id
    db.commit()
    try:
        response = source.fetch(req)
        seen = datetime.now(UTC).isoformat()
        envelope = dict(request=req, response=response)
        data = canonical(envelope)
        ref = RawVendorSnapshotRepository().add_if_changed(
            db,
            RawVendorSnapshot(
                source_name=SOURCE,
                dataset=RAW,
                batch_id=batch_id,
                snapshot_date=dates[-1],
                raw_payload=envelope,
                row_hash=sha256(data).hexdigest(),
            ),
        )
        batch.request_params = dict(
            **params,
            observed_at_utc=seen,
            raw_snapshot_refs=[_ref(ref.batch_id, ref.snapshot_id, data, ref.inserted)],
        )
        # Commit the envelope, reference and terminal status together. A failed
        # transaction must never leave a valid receipt owned by an unfinished batch.
        failure = None
        try:
            _decode(response, dates, digest)
            if not ref.inserted:
                raise ValueError("CSI dividend receipt already owned by a different batch")
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            failure = exc
        repo.finish_batch(
            db,
            batch,
            status="failed" if failure else "success",
            row_count=1,
            accepted_count=int(ref.inserted),
            rejected_count=0,
            error_message=f"invalid CSI response: {type(failure).__name__}" if failure else None,
        )
        db.commit()
    except BaseException as exc:
        db.rollback()
        batch = db.get(ImportBatch, batch_id)
        if batch.status == "running":
            repo.finish_batch(
                db,
                batch,
                status="failed",
                row_count=0,
                accepted_count=0,
                rejected_count=0,
                error_message=f"CSI dividend capture failed: {type(exc).__name__}",
            )
            db.commit()
        raise
    if failure:
        raise failure


def require_memory(db: Session):
    url = db.get_bind().engine.url
    if url.get_backend_name() != "duckdb" or url.database != ":memory:":
        raise ValueError("CSI dividend ingestion requires an isolated in-memory DuckDB")


def receipts(db: Session, days, *, capture=False):
    require_memory(db)
    plan = schedule(days)
    saved = _saved(db, plan)
    existing = len(saved)
    if capture:
        db.commit()  # DuckDB now() is transaction-stable. Start each batch after its request stamp.
        for key, spec in plan.items():
            if key not in saved:
                _capture(db, *spec)
        saved = _saved(db, plan)
    if saved.keys() != plan.keys():
        raise ValueError("incomplete CSI dividend receipts")
    return saved, len(saved) - existing
