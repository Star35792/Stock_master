"""A single bounded CSI raw receipt. All writes target a fresh, isolated DuckDB."""

import gzip
from contextlib import contextmanager
from datetime import UTC, date, datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path

from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from app.models.market import AlternativeDataSnapshot, TradingCalendar
from app.models.raw import ImportBatch, RawVendorSnapshot
from app.models.system import JobLog
from app.services.csi300_history import canonical, decode
from app.services.csi_dividend_capture import require_memory

PATH = Path("data/backtests/20261229-2120-csi-dividend-raw.json.gz")
VERSION = "csi_dividend_raw_v1"
LIMIT = 3_000_000


def calendar_hash(days):
    return sha256(canonical([[s, d.isoformat()] for s in ("SH", "SZ") for d in days])).hexdigest()


@contextmanager
def memory(days):
    engine = create_engine(
        "duckdb:///:memory:", hide_parameters=True, connect_args={"config": {"temp_directory": ""}}
    )
    try:
        with engine.begin() as con:
            for schema in ("raw", "market", "metadata"):
                con.execute(text(f"CREATE SCHEMA {schema}"))
            for table in (
                TradingCalendar,
                ImportBatch,
                RawVendorSnapshot,
                AlternativeDataSnapshot,
                JobLog,
            ):
                table.__table__.create(con)
        with Session(engine) as db:
            db.add_all(
                TradingCalendar(exchange=s, trade_date=d, is_open=True)
                for s in ("SH", "SZ")
                for d in days
            )
            db.commit()
            yield db
    finally:
        engine.dispose()


def _records(db, model):
    rows = []
    for row in db.scalars(select(model).order_by(model.id)):
        item = {}
        for key in model.__mapper__.column_attrs.keys():
            if key == "metadata_":  # Keep terminal job facts, never the process lease token.
                continue
            value = getattr(row, key)
            if isinstance(value, datetime):
                value = value.astimezone(UTC)
            item[key] = value.isoformat() if isinstance(value, date) else value
        rows.append(item)
    return rows


def evidence(db):
    return dict(
        batches=_records(db, ImportBatch),
        snapshots=_records(db, RawVendorSnapshot),
        jobs=_records(db, JobLog),
    )


def restore(db, document, days, count):
    require_memory(db)
    if document["calendar_sha256"] != calendar_hash(days):
        raise ValueError("CSI dividend calendar changed")
    jobs = document["jobs"]
    if [j["job_name"] for j in jobs] != [
        "capture_csi_dividend_total_return",
        "publish_csi_dividend_total_return",
    ] or any(
        j["status"] != "success"
        or j["rows_inserted"] != inserted
        or j["rows_read"] != count
        or j["rows_failed"]
        or j["error_message"]
        or datetime.fromisoformat(j["started_at"]) > datetime.fromisoformat(j["finished_at"])
        for j, inserted in zip(jobs, (count, len(days)), strict=True)
    ):
        raise ValueError("invalid CSI dividend job audit")
    for field, model in (("batches", ImportBatch), ("snapshots", RawVendorSnapshot)):
        if len(document[field]) != count:
            raise ValueError("incomplete CSI dividend raw evidence")
        for row in document[field]:
            if set(row) != set(model.__mapper__.column_attrs.keys()):
                raise ValueError("unexpected CSI dividend receipt fields")
            attrs = dict(row)
            for key in ("started_at", "finished_at", "created_at"):
                if key in attrs:
                    attrs[key] = datetime.fromisoformat(row[key])
            if "snapshot_date" in attrs:
                attrs["snapshot_date"] = date.fromisoformat(row["snapshot_date"])
            db.add(model(**attrs))
    db.commit()


def write(stream, document):
    raw = canonical(document)
    payload = canonical(dict(sha256=sha256(raw).hexdigest(), document=document))
    compressed = gzip.compress(payload, compresslevel=9, mtime=0)
    if len(compressed) >= LIMIT or len(payload) >= LIMIT:
        raise ValueError("oversized CSI dividend receipt")
    stream.write(compressed)
    return sha256(compressed).hexdigest()


def read(path, expected):
    with path.open("rb") as stream:
        data = stream.read(LIMIT)
    if not 0 < len(data) < LIMIT or sha256(data).hexdigest() != expected:
        raise ValueError("CSI dividend receipt file size or digest changed")
    with gzip.GzipFile(fileobj=BytesIO(data)) as archive:
        raw = archive.read(LIMIT)
    if len(raw) >= LIMIT:
        raise ValueError("oversized CSI dividend receipt")
    envelope = decode(raw.decode("utf8"))
    doc = envelope["document"]
    if (
        set(envelope) != {"sha256", "document"}
        or sha256(canonical(doc)).hexdigest() != envelope["sha256"]
        or doc["version"] != VERSION
        or doc["status"] != "success"
        or doc["research_only"] is not True
        or doc["pit_verified"] is not False
    ):
        raise ValueError("unverified or failed CSI dividend receipt")
    return doc
