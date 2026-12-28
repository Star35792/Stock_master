"""One frozen batch set in the existing control database. No schema initialization."""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.models.raw import ImportBatch, RawVendorSnapshot
from app.repositories.market import TradingCalendarRepository
from app.repositories.raw import RawDailyBarImportRepository
from app.utils.trading_session import SHANGHAI, session_settle_at
from scripts.ingest.industry_etf_contract import END, SOURCE_HASH, START, check_days, digest
from scripts.ingest.industry_etf_sources import COUNT, DATASET, Packet, check_scope


@dataclass(frozen=True, slots=True)
class Receipt:
    symbol: str
    source: str
    snapshot_id: int
    batch_id: int
    sha256: str
    observed_at: datetime
    finished_at: datetime


def path():
    root = Path(__file__).resolve().parents[2]
    expected = root / "data" / "stock_master.duckdb"
    if (
        Path.cwd() != root or not expected.is_file() or expected.resolve() != expected
        or Path(settings.metadata_db_path).resolve(strict=True) != expected
    ):
        raise ValueError("run in the backend owning the existing main database")
    return expected


@contextmanager
def control(*, write=False):
    target = path()
    engine = create_engine(f"duckdb:///{target.as_posix()}", connect_args={"read_only": not write})
    try:
        with engine.connect() as connection:
            yield connection
    finally:
        engine.dispose()


def calendar(db):
    repo = TradingCalendarRepository()
    sh, sz = (tuple(repo.list_open_dates(
        db, exchange=venue, start_date=START, end_date=END,
    )) for venue in ("SH", "SZ"))
    check_days(sh)
    if sh != sz:
        raise ValueError("Shanghai and Shenzhen calendars differ")
    return sh


def _params(packet):
    return {
        "symbol": packet.key[0], "endpoint": packet.payload["endpoint"],
        "observed_at_utc": packet.observed_at.isoformat(), "response_sha256": packet.sha256,
        "scope": "raw_only", "source_set_sha256": SOURCE_HASH,
    }


def _batch_no(packet):
    return "industry_"+digest(_params(packet))[:48]


def verify_packets(packets):
    if check_scope(packets) != SOURCE_HASH:
        raise ValueError("source set differs from the reviewed industry ETF version")
    now = datetime.now(UTC)
    if any(
        p.observed_at.tzinfo is None or p.observed_at.utcoffset() != now.utcoffset()
        or not session_settle_at(END) <= p.observed_at <= now for p in packets
    ):
        raise ValueError("inconsistent ETF observation time")


def read(db):
    snapshots = db.scalars(select(RawVendorSnapshot).where(
        RawVendorSnapshot.dataset == DATASET,
    ).limit(COUNT+1)).all()
    batches = db.scalars(select(ImportBatch).where(
        ImportBatch.dataset == DATASET,
    ).limit(COUNT+1)).all()
    if not snapshots and not batches:
        return (), ()
    by_id = {b.id: b for b in batches}
    if (
        len(snapshots) != COUNT or len(batches) != COUNT
        or set(by_id) != {s.batch_id for s in snapshots}
        or len(db.scalars(select(RawVendorSnapshot.id).where(
            RawVendorSnapshot.batch_id.in_(by_id),
        ).limit(COUNT+1)).all()) != COUNT
    ):
        raise ValueError("partial or duplicated industry ETF archive")
    packets = []
    receipts = []
    now = datetime.now(UTC)
    for row in snapshots:
        batch = by_id[row.batch_id]
        observed = datetime.fromisoformat(batch.request_params["observed_at_utc"])
        p = Packet(row.source_name, row.raw_payload, observed)
        n = len(p.payload["rows"])
        if (
            row.id <= 0 or batch.id <= 0 or batch.status != "success" or batch.source_type != "api"
            or batch.source_name != p.source or row.row_hash != p.sha256
            or batch.request_params != _params(p) or batch.batch_no != _batch_no(p)
            or batch.error_message is not None or batch.file_path is not None
            or (batch.row_count, batch.accepted_count, batch.rejected_count) != (n, n, 0)
            or row.snapshot_date != observed.astimezone(SHANGHAI).date()
            or not batch.finished_at or not observed <= batch.started_at <= batch.finished_at <= now
        ):
            raise ValueError("unverified raw ETF receipt")
        packets.append(p)
        receipts.append(Receipt(
            *p.key, row.id, batch.id, row.row_hash, observed, batch.finished_at.astimezone(UTC),
        ))
    verify_packets(packets)
    return (
        tuple(sorted(packets, key=lambda p: p.key)),
        tuple(sorted(receipts, key=lambda r: (r.symbol, r.source))),
    )


def archive():
    with control() as conn, Session(bind=conn) as db:
        return calendar(db), *read(db)


def append(conn, packets):
    """Caller holds the main writer lock. A second process may already have completed it."""
    verify_packets(packets)
    with Session(bind=conn, autoflush=False) as db, db.begin():
        calendar(db)
        existing, receipts = read(db)
        if existing:
            return receipts
        repo = RawDailyBarImportRepository()
        for packet in packets:
            batch = repo.create_batch(
                db, batch_no=_batch_no(packet), source_name=packet.source,
                source_type="api", dataset=DATASET, request_params=_params(packet),
            )
            db.add(RawVendorSnapshot(
                batch_id=batch.id, source_name=packet.source, dataset=DATASET,
                snapshot_date=packet.observed_at.astimezone(SHANGHAI).date(),
                raw_payload=packet.payload, row_hash=packet.sha256,
            ))
            n = len(packet.payload["rows"])
            repo.finish_batch(
                db, batch, status="success", row_count=n, accepted_count=n, rejected_count=0,
            )
        db.flush()
        db.expunge_all()
        written, receipts = read(db)
        if written != tuple(sorted(packets, key=lambda p: p.key)):
            raise ValueError("ETF payload changed during storage")
    return receipts
