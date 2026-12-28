"""Verify one 603883.SH issuer PDF. Only --store may append one immutable raw receipt."""

import argparse
import json
import re
from base64 import b64decode, b64encode
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from decimal import Decimal as D
from hashlib import sha256
from unicodedata import normalize

from sqlalchemy import String, cast, select

from app.models.market import (
    AlternativeDataSnapshot as Snapshot,
    CorporateAction,
    Security,
    TradingCalendar,
)
from app.models.raw import ImportBatch, RawVendorSnapshot
from app.utils.duckdb_write_lock import duckdb_write_lock
from app.utils.trading_session import SHANGHAI
from scripts.ingest.advance_510300_research_market import _body
from scripts.ingest.collect_002013_exchange import Receipt, _control, _memory, _utc, digest
from scripts.ingest.collect_510300_research_evidence import store
from scripts.ingest.review_510300_cash_distribution import issuer_text

SYMBOL = "603883.SH"
NUMBER = "1220415873"
SOURCE = "cninfo_603883"
RAW = "stock_603883_distribution_evidence_v1"
MARKET = "stock_603883_distribution_observation_v1"
PREFIX = "div603883"
APPROVED, DISCLOSED = date(2024, 6, 13), date(2024, 6, 21)
RECORD, EX_DATE = date(2024, 6, 26), date(2024, 6, 27)
URL = f"https://static.cninfo.com.cn/finalpage/{DISCLOSED}/{NUMBER}.PDF"
PDF_BYTES = 506278
PDF_HASH = "2bb9dde20890e6057c1e38623ab37eafc6dd79ac985fa6686fa9520e81f9684b"
PACKET_HASH = "423ec086b6f7063e4cd1f97a42c163f8f220eae4f9c16498f45427d92831eda5"
CASH, BASE, SPECIAL, TRANSFER = D(".66"), D(".50"), D(".16"), D(".30")
VENDOR = "hithink_finance_dump"
OVERLAP = (
    (46142, SYMBOL, EX_DATE, "cash_dividend", D(".160000"), D("0E-8"), None, D("0E-8"),
     D("0.000000"), None, VENDOR, None, None, None),
    (46143, SYMBOL, EX_DATE, "mixed", D(".500000"), D(".30000000"), None, D("0E-8"),
     D("0.000000"), None, VENDOR, None, None, None),
)
IDENTITY = (SYMBOL, "603883", "SH", "CNY", "stock", date(2015, 4, 23), None, "hithink_finance")
DATES = (APPROVED, DISCLOSED, RECORD, EX_DATE)
SESSIONS = tuple(
    (venue, d, True, "derived_market_daily_bar") for venue in ("SH", "SZ") for d in DATES
)


@dataclass(frozen=True, slots=True)
class Distribution:
    symbol: str
    disclosed: date
    record_date: date
    ex_date: date
    payment_date: date
    listed_date: date
    cash_per_share: D
    transfer_ratio: D
    receipt: Receipt
    controls_sha256: str
    sha256: str
    research_only: bool = True
    pit_verified: bool = False


def _payload(body):
    if (
        len(body) != PDF_BYTES or not body.startswith(b"%PDF-")
        or sha256(body).hexdigest() != PDF_HASH
    ):
        raise ValueError("unreviewed 603883 PDF bytes")
    packet = dict(
        symbol=SYMBOL, start=str(DISCLOSED), end=str(DISCLOSED), endpoint=URL,
        rows=[dict(
            pdf_base64=b64encode(body).decode("ascii"), bytes=len(body), pdf_sha256=PDF_HASH,
        )],
    )
    if digest(packet) != PACKET_HASH:
        raise ValueError("unreviewed 603883 response")
    return packet


def _check_pdf(packet):
    try:
        data = packet["rows"][0]["pdf_base64"]
        if not isinstance(data, str) or len(data) != (PDF_BYTES+2)//3*4:
            raise ValueError("unexpected PDF length")
        body = b64decode(data, validate=True)
    except (KeyError, IndexError, TypeError, ValueError) as error:
        raise ValueError("invalid archived 603883 PDF") from error
    if packet != _payload(body):
        raise ValueError("unexpected archived 603883 response")
    text = re.sub(r"\s+", "", normalize("NFKC", issuer_text(body)))
    date_row = "A股2024/6/26-2024/6/272024/6/272024/6/27"
    # The cover table and the implementation section must independently agree.
    amounts = (
        ("A股每股现金红利", CASH), ("基础分红每股派发", BASE), ("特别分红每股派发", SPECIAL),
        ("共每股派发", CASH), ("股东每股转增", TRANSFER),
        ("暂不扣缴所得税,实际派发现金红利为每股", CASH),
    )
    if (
        not text.startswith("证券代码:603883证券简称:老百姓公告编号:2024-039")
        or not text.endswith("董事会2024年6月21日") or "2023年年度权益分派实施公告" not in text
        or "2024年6月13日的2023年年度股东大会" not in text
        or text.count(date_row) != 2 or "差异化分红送转:否" not in text
        or "一并发放" not in text or "以资本公积金" not in text
        or "待实际转让股票时" not in text
        or re.findall(r"实际税负为([0-9]+)%", text) != ["20", "10"]
        or any(re.findall(k+r"([0-9.]+)[元股]", text) != [str(v)] for k, v in amounts)
        or "584,793,211股为基数" not in text or "385,963,519.26元" not in text
        or "转增175,437,963股" not in text or "760,231,174股" not in text
        or BASE+SPECIAL != CASH or 584793211*CASH != D("385963519.26")
        or int(584793211*TRANSFER) != 175437963 or 584793211+175437963 != 760231174
        or DATES != tuple(date(2024, 6, d) for d in (13, 21, 26, 27))
    ):
        raise ValueError("issuer distribution terms differ from reviewed values")


def _read(db):
    rows = db.scalars(select(RawVendorSnapshot).where(
        RawVendorSnapshot.dataset == RAW,
    ).limit(2)).all()
    batches = db.scalars(select(ImportBatch).where(ImportBatch.dataset == RAW).limit(2)).all()
    if not rows and not batches:
        return None
    if len(rows) != 1 or len(batches) != 1:
        raise ValueError("duplicate or incomplete 603883 batch")
    row, batch = rows[0], batches[0]
    params = batch.request_params
    if not isinstance(params, dict):
        raise ValueError("invalid 603883 request")
    captured, observed = (_utc(params.get(field)) for field in (
        "downloaded_at_utc", "observed_at_utc",
    ))
    if (
        row.id <= 0 or batch.id <= 0 or row.batch_id != batch.id
        or db.scalar(select(RawVendorSnapshot.id).where(
            RawVendorSnapshot.batch_id == batch.id, RawVendorSnapshot.id != row.id,
        ).limit(1)) is not None
        or row.source_name != SOURCE or batch.source_name != SOURCE
        or batch.source_type != "api" or batch.status != "success"
        or batch.error_message is not None or batch.file_path is not None
        or (batch.row_count, batch.accepted_count, batch.rejected_count) != (1, 1, 0)
        or not re.fullmatch(rf"{PREFIX}_{observed:%Y%m%d%H%M%S}_[0-9a-f]{{8}}", batch.batch_no)
        or row.snapshot_date != observed.astimezone(SHANGHAI).date()
        or not batch.finished_at or captured.astimezone(SHANGHAI).date() < DISCLOSED
        or not captured <= batch.started_at <= observed <= batch.finished_at <= datetime.now(UTC)
        or row.row_hash != PACKET_HASH or digest(row.raw_payload) != PACKET_HASH
        or params != dict(
            symbol=SYMBOL, scope="raw_only", endpoint=URL, observed_at_utc=observed.isoformat(),
            downloaded_at_utc=captured.isoformat(), response_sha256=PACKET_HASH,
        )
    ):
        raise ValueError("unverified 603883 receipt")
    _check_pdf(row.raw_payload)
    return Receipt(
        NUMBER, row.id, batch.id, PACKET_HASH, PDF_HASH, captured.isoformat(),
        observed.isoformat(), batch.finished_at.astimezone(UTC).isoformat(),
    )


def _append(db, packet, captured):
    previous = _read(db)
    if previous:
        return previous
    if digest(packet) != PACKET_HASH:
        raise ValueError("inconsistent 603883 payload")
    stored = store(
        db, SOURCE, URL, packet["rows"], dataset=RAW, symbol=SYMBOL,
        start=DISCLOSED, end=DISCLOSED, batch_prefix=PREFIX,
    )
    if stored["unchanged"] or stored["sha256"] != PACKET_HASH:
        raise ValueError("unbound 603883 receipt")
    batch = db.get(ImportBatch, stored["batch_id"])
    batch.request_params = {**batch.request_params, "downloaded_at_utc": captured.isoformat()}
    batch.finished_at = datetime.now(UTC)
    db.flush()
    db.expunge_all()
    return _read(db)


def _control_hash(identity, sessions, actions):
    return digest([[list(map(str, row)) for row in group] for group in (
        [identity], sessions, actions,
    )])


def _controls(db):
    identity = db.execute(select(
        Security.symbol, Security.raw_symbol, Security.exchange, Security.currency,
        Security.security_type, Security.list_date, Security.delist_date, Security.source_name,
    ).where(Security.symbol == SYMBOL)).one_or_none()
    sessions = tuple(db.execute(select(
        TradingCalendar.exchange, TradingCalendar.trade_date,
        TradingCalendar.is_open, TradingCalendar.source_name,
    ).where(
        TradingCalendar.exchange.in_(("SH", "SZ")), TradingCalendar.trade_date.in_(DATES),
    ).order_by(TradingCalendar.exchange, TradingCalendar.trade_date)))
    a = CorporateAction
    fields = (a.cash_dividend, a.bonus_share_ratio, a.transfer_share_ratio,
              a.rights_issue_ratio, a.rights_issue_price, a.split_ratio)
    rows = db.execute(select(
        a.id, a.symbol, a.ex_date, a.action_type, *(cast(f, String) for f in fields),
        a.source_name, a.record_date, a.payment_date, a.source_event_id,
    ).where(a.symbol == SYMBOL, a.ex_date == EX_DATE).order_by(a.id).limit(3))
    actions = tuple(
        (*row[:4], *(D(v) if v is not None else None for v in row[4:10]), *row[10:])
        for row in rows
    )
    if identity != IDENTITY or sessions != SESSIONS or actions != OVERLAP:
        raise ValueError("different 603883 identity, calendar or action rows")
    return _control_hash(identity, sessions, actions)


def _market(receipt, control):
    """A single isolated market observation. Never overwrite either issuer-action row."""
    if (
        not isinstance(receipt, Receipt) or receipt.number != NUMBER
        or receipt.pdf_sha256 != PDF_HASH or receipt.sha256 != PACKET_HASH
        or type(receipt.snapshot_id) is not int or type(receipt.batch_id) is not int
        or receipt.snapshot_id <= 0 or receipt.batch_id <= 0
        or _utc(receipt.downloaded_at_utc).astimezone(SHANGHAI).date() < DISCLOSED
        or not (_utc(receipt.downloaded_at_utc) <= _utc(receipt.observed_at_utc)
                <= _utc(receipt.finished_at_utc) <= datetime.now(UTC))
        or control != _control_hash(IDENTITY, SESSIONS, OVERLAP)
    ):
        raise ValueError("unbound 603883 market evidence")
    fields = dict(
        approved=str(APPROVED), record_date=str(RECORD), ex_date=str(EX_DATE),
        payment_date=str(EX_DATE), listed_date=str(EX_DATE), base_cash=str(BASE),
        special_cash=str(SPECIAL), transfer_ratio=str(TRANSFER), capital_reserve=True,
        receipt=asdict(receipt), controls_sha256=control, research_only=True, pit_verified=False,
    )
    with _memory(Snapshot) as db:
        db.add(Snapshot(
            dataset=MARKET, snapshot_date=DISCLOSED, item_key=NUMBER, symbol=SYMBOL, value=CASH,
            attributes=fields, source_name=SOURCE,
        ))
        db.flush()
        db.expunge_all()
        dataset, published, key, symbol, amount, attrs, source = db.execute(select(
            Snapshot.dataset, Snapshot.snapshot_date, Snapshot.item_key, Snapshot.symbol,
            cast(Snapshot.value, String), Snapshot.attributes, Snapshot.source_name,
        )).one()
    if (dataset, published, key, symbol, D(amount), attrs, source) != (
        MARKET, DISCLOSED, NUMBER, SYMBOL, CASH, fields, SOURCE,
    ):
        raise ValueError("changed 603883 market observation")
    signature = digest([dataset, str(published), key, symbol, amount, attrs, source])
    return Distribution(
        symbol, published, date.fromisoformat(attrs["record_date"]),
        date.fromisoformat(attrs["ex_date"]), date.fromisoformat(attrs["payment_date"]),
        date.fromisoformat(attrs["listed_date"]), D(amount).quantize(CASH),
        D(attrs["transfer_ratio"]), receipt, control, signature,
    )


def validate(proof):
    if (
        not isinstance(proof, Distribution)
        or proof != _market(proof.receipt, proof.controls_sha256)
    ):
        raise ValueError("invalid 603883 distribution proof")


def load_distribution() -> Distribution:
    """Offline only. Rebuild from one verified raw receipt and current market controls."""
    with _control() as db:
        control = _controls(db)
        receipt = _read(db)
    if receipt is None:
        raise ValueError("missing verified 603883 raw evidence")
    return _market(receipt, control)


def collect(*, persist=False):
    if type(persist) is not bool:
        raise ValueError("explicit storage mode required")
    if persist:
        with _control() as db:
            _controls(db)
            existing = _read(db)
        if existing:
            return dict(status="reused", **asdict(load_distribution()))
    body = _body(URL, byte_limit=PDF_BYTES)
    captured = datetime.now(UTC)
    packet = _payload(body)
    with _memory(ImportBatch, RawVendorSnapshot) as db:
        _append(db, packet, captured)
    if not persist:
        return dict(
            status="dry_run", pdf_bytes=len(body), pdf_sha256=PDF_HASH,
            evidence_sha256=PACKET_HASH, market_verified=False,
        )
    with duckdb_write_lock(timeout_seconds=10):
        with _control(write=True) as db:
            control = _controls(db)
            reused = bool(_read(db))
            saved = _append(db, packet, captured)
        result = load_distribution()
        if result != _market(saved, control):
            raise ValueError("changed 603883 proof after storage")
    return dict(status="reused" if reused else "stored", **asdict(result))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", action="store_true", help="append verified raw evidence")
    print(json.dumps(collect(persist=parser.parse_args().store), default=str, sort_keys=True))
