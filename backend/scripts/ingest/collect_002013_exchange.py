"""Verify the 002013.SZ share exchange. Only --store may append three raw documents."""

import argparse
import json
import re
from base64 import b64decode, b64encode
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from unicodedata import normalize

from sqlalchemy import String, cast, create_engine, select
from sqlalchemy.orm import Session

from app.backtest.cash_actions import ShareAction
from app.config.settings import settings
from app.models.market import AlternativeDataSnapshot as Snapshot, Security, TradingCalendar
from app.models.raw import ImportBatch, RawVendorSnapshot
from app.utils.duckdb_write_lock import duckdb_write_lock
from app.utils.trading_session import SHANGHAI
from scripts.ingest.advance_510300_research_market import _body
from scripts.ingest.collect_510300_research_evidence import canonical_evidence, store
from scripts.ingest.review_510300_cash_distribution import issuer_text

OLD, NEW = "002013.SZ", "600372.SH"
RAW = "stock_002013_exchange_evidence_v1"
MARKET = "stock_002013_exchange_observation_v1"
SOURCE = "cninfo_002013_600372"
CALENDAR_SOURCE = "derived_market_daily_bar"
RECORD, END = date(2023, 3, 16), date(2023, 3, 17)
REGISTERED, DISCLOSED, LISTED = date(2023, 4, 13), date(2023, 4, 14), date(2023, 4, 19)
CHECK_DAYS = (RECORD, END, REGISTERED, DISCLOSED, LISTED)
RATIO = Decimal("0.6647")
EXERCISE_END = date(2023, 2, 23)
EVIDENCE_SHA256 = "b48d5af9a955d1bdc52f282effafa27c52107bf001e93f18f9015f0fb375db70"
PREFIX = "swap002013"
LIMIT = 260_000


@dataclass(frozen=True, slots=True)
class Document:
    number: str
    published: date
    size: int
    pdf_sha256: str
    checks: tuple[str, ...]

    @property
    def url(self):
        return f"https://static.cninfo.com.cn/finalpage/{self.published}/{self.number}.PDF"


DOCUMENTS = (
    Document(
        "1215964209", date(2023, 2, 25), 109267,
        "01ec5bb7a85af75a1a6ec211abb9fa99391f7e7b2bf106f573970c80cae28b8b",
        ("证券代码:002013", "2023-029", "2023年2月17日至2023年2月23日",
         "没有投资者申报行使中航机电现金选择权", "继续停牌直至终止上市"),
    ),
    Document(
        "1216138339", END, 208045,
        "fca85b941e7b20cc442e0c49a77cb1da209888c8a1c6b5803fe651047c050621",
        ("股票代码:600372", "临2023-020", "中航机电股票将于2023年3月17日起终止上市",
         "换股股权登记日为2023年3月16日", "每1股中航机电股票将转换为0.6647股中航电子股票",
         "尾数从大到小排序", "计算机系统随机发放"),
    ),
    Document(
        "1216405548", DISCLOSED, 179703,
        "bf814210966eface055120ca0ae96601299837278396c53b0f412ae2c0afd578",
        ("股票代码:600372", "临2023-025", "中航工业机电系统股份有限公司",
         "2023年4月13日取得中国证券登记结算", "证券变更登记证明",
         "无限售流通股2,567,240,755股", "上市流通日期为2023年4月19日"),
    ),
)


@dataclass(frozen=True, slots=True)
class Receipt:
    number: str
    snapshot_id: int
    batch_id: int
    sha256: str
    pdf_sha256: str
    downloaded_at_utc: str
    observed_at_utc: str
    finished_at_utc: str


@dataclass(frozen=True, slots=True)
class Exchange:
    action: ShareAction
    registered_date: date
    disclosed_date: date
    evidence_sha256: str
    sha256: str
    receipts: tuple[Receipt, ...]
    calendar_source: str = CALENDAR_SOURCE
    research_only: bool = True
    pit_verified: bool = False


def digest(data) -> str:
    return sha256(canonical_evidence(data)).hexdigest()


def _row(doc: Document, body: bytes) -> dict:
    if (
        not body.startswith(b"%PDF-") or len(body) != doc.size or len(body) > LIMIT
        or sha256(body).hexdigest() != doc.pdf_sha256
    ):
        raise ValueError(f"unreviewed document bytes for {doc.number}")
    return {
        "pdf_base64": b64encode(body).decode("ascii"), "bytes": len(body),
        "pdf_sha256": doc.pdf_sha256,
    }


def _payload(doc: Document, body: bytes) -> dict:
    return dict(
        symbol=OLD, start=str(doc.published), end=str(doc.published),
        endpoint=doc.url, rows=[_row(doc, body)],
    )


def _capture() -> tuple:
    packets = []
    for doc in DOCUMENTS:
        body = _body(doc.url, byte_limit=LIMIT)
        captured = datetime.now(UTC)
        packets.append((_payload(doc, body), captured))
    return tuple(packets)


def _check_pdf(doc: Document, payload: dict) -> None:
    try:
        encoded = payload["rows"][0]["pdf_base64"]
        if not isinstance(encoded, str) or len(encoded) > 4*LIMIT//3+4:
            raise ValueError("out-of-scope PDF")
        body = b64decode(encoded, validate=True)
    except (KeyError, TypeError, ValueError, IndexError) as error:
        raise ValueError("invalid archived PDF") from error
    if payload != _payload(doc, body):
        raise ValueError("unexpected packet contents")
    text = re.sub(r"\s+", "", normalize("NFKC", issuer_text(body)))
    if not all(phrase in text for phrase in doc.checks):
        raise ValueError(f"issuer terms do not support the reviewed exchange: {doc.number}")

    def dates(pattern):
        return {
            date(int(y), int(m), int(d))
            for y, m, d in re.findall(pattern + r"([0-9]{4})年([0-9]+)月([0-9]+)日", text)
        }

    if doc.number == "1215964209":
        valid = dates(r"申报期为2023年2月17日至") == {EXERCISE_END}
    elif doc.number == "1216138339":
        ratios = re.findall(r"每1股中航机电股票将转换为([0-9.]+)股中航电子股票", text)
        valid = (
            dates("换股股权登记日为") == {RECORD} and dates("中航机电股票将于") == {END}
            and {Decimal(v) for v in ratios} == {RATIO}
        )
    else:
        valid = (
            dates("公司于") == {REGISTERED} and dates("上市流通日期为") == {LISTED}
            and doc.published == DISCLOSED
        )
    if not valid:
        raise ValueError("issuer terms do not match the projected observation")


def _utc(stamp: str) -> datetime:
    if not isinstance(stamp, str):
        raise ValueError("missing UTC evidence timestamp")
    value = datetime.fromisoformat(stamp)
    if value.utcoffset() != UTC.utcoffset(None):
        raise ValueError("expected UTC evidence timestamp")
    return value


def _receipt(doc: Document, row: RawVendorSnapshot, batch: ImportBatch) -> Receipt:
    params = batch.request_params or {}
    if not isinstance(params, dict):
        raise ValueError("invalid receipt parameters")
    observed = _utc(params.get("observed_at_utc", ""))
    captured = _utc(params.get("downloaded_at_utc", ""))
    expected = {
        "symbol": OLD, "scope": "raw_only", "endpoint": doc.url,
        "observed_at_utc": observed.isoformat(), "downloaded_at_utc": captured.isoformat(),
        "response_sha256": row.row_hash,
    }
    if (
        row.id <= 0 or batch.id <= 0 or batch.id != row.batch_id
        or row.source_name != SOURCE or batch.source_name != SOURCE
        or row.dataset != RAW or batch.dataset != RAW
        or batch.source_type != "api" or batch.status != "success"
        or batch.file_path is not None or batch.error_message is not None or params != expected
        or (batch.row_count, batch.accepted_count, batch.rejected_count) != (1, 1, 0)
        or not re.fullmatch(rf"{PREFIX}_{observed:%Y%m%d%H%M%S}_[0-9a-f]{{8}}", batch.batch_no)
        or row.row_hash != digest(row.raw_payload)
        or row.snapshot_date != observed.astimezone(SHANGHAI).date()
        or captured.astimezone(SHANGHAI).date() < doc.published or not batch.finished_at
        or not captured <= batch.started_at <= observed <= batch.finished_at <= datetime.now(UTC)
    ):
        raise ValueError("inconsistent raw exchange receipt")
    _check_pdf(doc, row.raw_payload)
    return Receipt(
        doc.number, row.id, batch.id, row.row_hash, doc.pdf_sha256,
        captured.isoformat(), observed.isoformat(), batch.finished_at.astimezone(UTC).isoformat(),
    )


def _read(db: Session) -> tuple[Receipt, ...]:
    count = len(DOCUMENTS)
    rows = db.scalars(select(RawVendorSnapshot).where(
        RawVendorSnapshot.dataset == RAW,
    ).limit(count+1)).all()
    batches = db.scalars(select(ImportBatch).where(
        ImportBatch.dataset == RAW,
    ).limit(count+1)).all()
    if not rows and not batches:
        return ()
    if not all(
        isinstance(r.raw_payload, dict) and isinstance(r.raw_payload.get("endpoint"), str)
        for r in rows
    ):
        raise ValueError("missing exchange endpoint")
    keyed = {r.raw_payload["endpoint"]: r for r in rows}
    lookup = {b.id: b for b in batches}
    if (
        len(rows) != count or len(batches) != count or set(keyed) != {d.url for d in DOCUMENTS}
        or set(lookup) != {r.batch_id for r in rows}
        or len(db.scalars(select(RawVendorSnapshot.id).where(
            RawVendorSnapshot.batch_id.in_(lookup),
        ).limit(count+1)).all()) != count
    ):
        raise ValueError("duplicate, missing or conflicting exchange batches")
    receipts = tuple(_receipt(d, keyed[d.url], lookup[keyed[d.url].batch_id]) for d in DOCUMENTS)
    if digest([r.sha256 for r in receipts]) != EVIDENCE_SHA256:
        raise ValueError("changed source set for the exchange")
    return receipts


def _append(db: Session, packets: tuple) -> tuple[Receipt, ...]:
    """Caller holds the writer lock and a single transaction. Never overwrite a prior batch."""
    prior = _read(db)
    if prior:
        return prior
    for doc, (payload, captured) in zip(DOCUMENTS, packets, strict=True):
        result = store(
            db, SOURCE, doc.url, payload["rows"], dataset=RAW, symbol=OLD,
            start=doc.published, end=doc.published, batch_prefix=PREFIX,
        )
        if result["unchanged"] or result["sha256"] != digest(payload):
            raise ValueError("unbound or changed receipt")
        batch = db.get(ImportBatch, result["batch_id"])
        # Generic store records its own stamp. Preserve the earlier download separately.
        batch.request_params = {**batch.request_params, "downloaded_at_utc": captured.isoformat()}
        batch.finished_at = datetime.now(UTC)
    db.flush()
    db.expunge_all()
    return _read(db)


def _controls(db: Session) -> str:
    """Cross-check identities and the specific derived sessions, not a tradability guarantee."""
    securities = tuple(db.execute(select(
        Security.symbol, Security.raw_symbol, Security.exchange, Security.currency,
        Security.security_type, Security.list_date, Security.delist_date, Security.source_name,
    ).where(Security.symbol.in_((OLD, NEW))).order_by(Security.symbol)).tuples())
    if securities != (
        (OLD, OLD, "SZ", "CNY", "stock", date(2004, 7, 5), END, "baostock_status"),
        (NEW, "600372", "SH", "CNY", "stock", date(2001, 7, 6), None, "hithink_finance"),
    ):
        raise ValueError("exchange identities or listing dates differ")
    sessions = tuple(db.execute(select(
        TradingCalendar.exchange, TradingCalendar.trade_date,
        TradingCalendar.is_open, TradingCalendar.source_name,
    ).where(
        TradingCalendar.exchange.in_(("SH", "SZ")), TradingCalendar.trade_date.in_(CHECK_DAYS),
    ).order_by(TradingCalendar.exchange, TradingCalendar.trade_date)).tuples())
    if sessions != tuple(
        (exchange, day, True, CALENDAR_SOURCE) for exchange in ("SH", "SZ") for day in CHECK_DAYS
    ):
        raise ValueError("exchange dates not confirmed on both calendars")
    return digest([[list(map(str, row)) for row in records] for records in (securities, sessions)])


@contextmanager
def _control(*, write=False):
    root = Path(__file__).resolve().parents[2]
    path = root / "data" / "stock_master.duckdb"
    if (
        Path.cwd() != root or not path.is_file() or path.resolve() != path
        or Path(settings.metadata_db_path).resolve(strict=True) != path
    ):
        raise ValueError("use the backend directory with its existing main database")
    engine = create_engine(f"duckdb:///{path.as_posix()}", connect_args={"read_only": not write})
    try:
        with Session(bind=engine) as db, db.begin():
            yield db
    finally:
        engine.dispose()


@contextmanager
def _memory(*models):
    engine = create_engine("duckdb:///:memory:", connect_args={"config": {
        "threads": 1, "memory_limit": "256MB", "max_temp_directory_size": "0B",
        "enable_external_access": "false",
    }})
    try:
        with engine.begin() as conn:
            for schema in ("raw", "market"):
                conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
            for model in models:
                model.__table__.create(conn)
        with Session(bind=engine) as db:
            yield db
    finally:
        engine.dispose()


def _market(receipts: tuple[Receipt, ...], control_sha256: str) -> Exchange:
    """Publish verified observations only to an isolated, disposable market projection."""
    if tuple((r.number, r.pdf_sha256) for r in receipts) != tuple(
        (d.number, d.pdf_sha256) for d in DOCUMENTS
    ):
        raise ValueError("wrong issuer evidence ordered for exchange")
    evidence = digest([r.sha256 for r in receipts])
    rows = []
    for doc, receipt, attrs in zip(DOCUMENTS, receipts, (
        dict(exercise_end=str(EXERCISE_END), exercised=False),
        dict(
            record=str(RECORD), effective=str(END), successor=NEW,
            fraction_rule="largest_remainder",
        ),
        dict(registered=str(REGISTERED), first_unrestricted=str(LISTED)),
    ), strict=True):
        rows.append((
            MARKET, doc.published, doc.number, OLD, RATIO if doc.published == END else None,
            dict(
                **attrs, receipt=asdict(receipt), control_sha256=control_sha256,
                evidence_sha256=evidence, research_only=True, pit_verified=False,
            ), SOURCE,
        ))
    with _memory(Snapshot) as db:
        for dataset, day, key, symbol, value, fields, source in rows:
            db.add(Snapshot(
                dataset=dataset, snapshot_date=day, item_key=key, symbol=symbol, value=value,
                attributes=fields, source_name=source,
            ))
        db.flush()
        db.expunge_all()
        market = [
            (dataset, day, key, symbol, Decimal(value) if value else None, fields, source)
            for dataset, day, key, symbol, value, fields, source in db.execute(select(
                Snapshot.dataset, Snapshot.snapshot_date, Snapshot.item_key, Snapshot.symbol,
                cast(Snapshot.value, String), Snapshot.attributes, Snapshot.source_name,
            ).order_by(Snapshot.snapshot_date))
        ]
    if market != rows:
        raise ValueError("equity observation changed in the isolated market layer")
    choice, terms, completion = market
    attributes = terms[5]
    registered = date.fromisoformat(completion[5]["registered"])
    disclosed = completion[1]
    action = ShareAction(
        MARKET, terms[3], "exchange", date.fromisoformat(attributes["record"]),
        date.fromisoformat(attributes["effective"]), terms[1], evidence,
        successor=attributes["successor"], ratio=terms[4].quantize(RATIO),
        credit_date=max(disclosed, registered),
        tradable_date=date.fromisoformat(completion[5]["first_unrestricted"]),
        fraction_rule=attributes["fraction_rule"], election="confirmed",
        election_source=choice[5]["receipt"]["sha256"],
    )
    signature = digest([
        (dataset, str(day), key, symbol, str(value), fields, source)
        for dataset, day, key, symbol, value, fields, source in market
    ])
    return Exchange(action, registered, disclosed, evidence, signature, receipts)


def load_exchange() -> Exchange:
    """Offline research entry point. Does not fetch or append missing originals."""
    with _control() as db:
        control = _controls(db)
        receipts = _read(db)
    if not receipts:
        raise ValueError("missing reviewed 002013 exchange evidence")
    return _market(receipts, control)


def collect(*, persist: bool = False) -> dict:
    if type(persist) is not bool:
        raise ValueError("explicit storage mode required")
    saved = ()
    if persist:
        with _control() as db:
            _controls(db)
            saved = _read(db)
    if saved:
        view = load_exchange()
        status = "reused"
    else:
        packets = _capture()
        with _memory(ImportBatch, RawVendorSnapshot) as db:
            trial = _append(db, packets)
        evidence = digest([r.sha256 for r in trial])
        if not persist:
            return dict(
                status="dry_run", documents=len(trial), evidence_sha256=evidence,
                pdf_bytes=sum(d.size for d in DOCUMENTS), market_verified=False,
            )
        with duckdb_write_lock(timeout_seconds=10):
            with _control(write=True) as db:
                control = _controls(db)
                reused = bool(_read(db))
                saved = _append(db, packets)
            # Keep the writer guard until a new, read-only session verifies the commit.
            view = load_exchange()
            if (
                view.receipts != saved or view.evidence_sha256 != evidence
                or view != _market(saved, control)
            ):
                raise ValueError("changed evidence after raw storage")
        status = "reused" if reused else "stored"
    return dict(status=status, **asdict(view))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", action="store_true", help="append only verified raw PDFs")
    report = collect(persist=parser.parse_args().store)
    print(json.dumps(report, default=str, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
