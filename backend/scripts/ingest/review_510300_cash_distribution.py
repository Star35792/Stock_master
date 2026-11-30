"""Validate explicitly reviewed 510300 cash distributions and their archived lineage."""

from __future__ import annotations

import json
import re
from base64 import b64decode, b64encode
from datetime import UTC, date, datetime, time
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from unicodedata import normalize

from pypdf import PdfReader
from pypdf.errors import PdfReadError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.market import CorporateAction, DailyBar
from app.models.raw import RawVendorSnapshot
from app.repositories.market import CorporateActionRepository, TradingCalendarRepository
from app.utils.trading_session import SHANGHAI
from scripts.ingest.collect_510300_research_evidence import SYMBOL, canonical_evidence, store

DATASET = "etf_510300_reviewed_distribution"
ISSUER_SOURCE = "issuer_disclosure"
PEER_SOURCE = "eastmoney_510300_distribution_review"
RELEASE_SOURCE = "local_510300_distribution_release"
RELEASE_ENDPOINT = "local:market.corporate_action"
SSE_HOST = "https://www.sse.com.cn"
PEER_URL = "https://fundf10.eastmoney.com/fhsp_510300.html"
PATH_PATTERN = re.compile(
    r"/disclosure/fund/announcement/c/(?:new/)?[0-9]{4}-[0-9]{2}-[0-9]{2}"
    r"/510300_[0-9]{8}_[A-Za-z0-9_-]+\.pdf"
)
CASH_TITLE = re.compile(r"分红|收益分配")
OTHER_ACTION = re.compile(r"折算|拆分|合并|停牌|复牌|终止上市|清算|更正|修订|取消")
DATE_FIELDS = ("announced_date", "record_date", "ex_date", "payment_date")
MANIFEST_FIELDS = {"notice_path", "pdf_sha256", "cash_per_share", *DATE_FIELDS}
PDF_DATE = r"([0-9]{4})年([0-9]{1,2})月([0-9]{1,2})日"


def issuer_text(pdf: bytes) -> str:
    try:
        reader = PdfReader(BytesIO(pdf), strict=True)
        if reader.is_encrypted or not 1 <= len(reader.pages) <= 8:
            raise ValueError("issuer PDF does not match the supported text notice format")
        return "\n".join(page.extract_text() for page in reader.pages)
    except PdfReadError as error:
        raise ValueError("the official distribution PDF could not be read") from error


def check_issuer(issuer: dict, text: str) -> None:
    compact = re.sub(r"\s+", "", normalize("NFKC", text))
    labels = ("公告送出日期:?", "权益登记日", "除息日", "现金红利发放日")
    for label, field in zip(labels, DATE_FIELDS, strict=True):
        dates = {date(*(int(part) for part in value)).isoformat()
                 for value in re.findall(label + PDF_DATE, compact)}
        if dates != {issuer[field]}:
            raise ValueError(f"issuer PDF {field} differs from the reviewed distribution")
    cash = re.findall(
        r"本次分红方案\(单位:元/10份基金份额\)([0-9]+\.[0-9]+)", compact,
    )
    if not re.search(r"基金主代码510300(?![0-9])", compact) or {
        Decimal(value) / 10 for value in cash
    } != {Decimal(issuer["cash_per_share"])}:
        raise ValueError("issuer PDF fund code or per-unit cash amount is inconsistent")


def load_manifest(path: Path) -> dict:
    with path.open("rb") as stream:
        contents = stream.read(4097)
    if len(contents) > 4096:
        raise ValueError("distribution review manifest exceeds 4 KiB")
    values = json.loads(contents)
    if not isinstance(values, dict) or set(values) != MANIFEST_FIELDS:
        raise ValueError("distribution review manifest fields do not match the contract")
    return manifest_values(values)


def manifest_values(values: dict) -> dict:
    path, digest = values["notice_path"], values["pdf_sha256"]
    if not (PATH_PATTERN.fullmatch(path) and re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise ValueError("distribution must identify an exact 510300 SSE PDF and SHA-256")
    announced, record, ex, pay = (date.fromisoformat(values[key]) for key in DATE_FIELDS)
    cash = Decimal(str(values["cash_per_share"]))
    if (
        not announced <= record < ex <= pay
        or not cash.is_finite() or not 0 < cash < Decimal("1000000000000")
        or cash != cash.quantize(Decimal("0.000001"))
    ):
        raise ValueError("distribution dates or cash per fund unit are invalid")
    return {**values, "cash_per_share": str(cash.quantize(Decimal("0.000001")))}


def dividend_tuple(record: dict) -> tuple:
    return (*[record[field] for field in DATE_FIELDS[1:]], Decimal(record["cash_per_share"]))


def check_peer(issuer: dict, peer: dict) -> None:
    index, detail = peer["index"], peer["detail"]
    amount = re.fullmatch(r"每10份派现金([0-9]+(?:\.[0-9]+)?)元", detail["每10份分红"])
    values = tuple(date.fromisoformat(detail[key][:10]).isoformat()
                   for key in ("权益登记日", "除息日", "分红发放日"))
    if (
        index["FUNDCODE"] != "510300" or not index["ID"]
        or index["PUBLISHDATEDesc"] != issuer["announced_date"]
        or amount is None or (*values, Decimal(amount.group(1)) / 10) != dividend_tuple(issuer)
    ):
        raise ValueError("Eastmoney dates or cash amount disagree with the reviewed SSE notice")


def evidence(
    values: dict, notices: list, index: list, details: list, pdf: bytes,
) -> tuple[dict, dict]:
    announced, path = values["announced_date"], values["notice_path"]
    published = [row for row in notices if row["URL"] == path and row["SSEDATE"] == announced]
    peer_rows = [row for row in index if row["PUBLISHDATEDesc"] == announced]
    detail_rows = [row for row in details if row["除息日"][:10] == values["ex_date"]]
    if len(published) != 1 or len(peer_rows) != 1 or len(detail_rows) != 1:
        raise ValueError("cash distribution requires one matching SSE notice and two peer entries")
    title = published[0]["TITLE"]
    if not CASH_TITLE.search(title) or OTHER_ACTION.search(title):
        raise ValueError("the notice is not a standalone cash distribution")
    if not pdf.startswith(b"%PDF-") or sha256(pdf).hexdigest() != values["pdf_sha256"]:
        raise ValueError("downloaded SSE PDF differs from the reviewed SHA-256")
    check_issuer(values, issuer_text(pdf))
    issuer = {**values, "title": title, "pdf_base64": b64encode(pdf).decode("ascii")}
    peer = {"index": peer_rows[0], "detail": detail_rows[0]}
    check_peer(issuer, peer)
    return issuer, peer


def confirm_release(db: Session, action_id: int, disclosed: date, ex: date) -> dict | None:
    existing = db.scalar(select(RawVendorSnapshot).where(
        RawVendorSnapshot.source_name == RELEASE_SOURCE,
        RawVendorSnapshot.dataset == DATASET,
        RawVendorSnapshot.raw_payload["rows"][0]["action_id"].as_integer() == action_id,
    ))
    if existing is not None:
        return {"id": existing.id, "sha256": existing.row_hash, "unchanged": True}
    # The caller has committed the market row, or has read a previously committed row.
    visible = datetime.now(UTC)
    if visible >= datetime.combine(ex, time(9, 15), tzinfo=SHANGHAI):
        return None
    confirmation = store(db, RELEASE_SOURCE, RELEASE_ENDPOINT, [{
        "action_id": action_id, "ex_date": str(ex), "market_visible_at": visible.isoformat(),
    }], dataset=DATASET, start=disclosed, end=ex)
    db.commit()
    return confirmation


def publish_distribution(db: Session, issuer: dict, peer: dict, *, baseline: date) -> dict:
    disclosed, record, ex, pay = (date.fromisoformat(issuer[key]) for key in DATE_FIELDS)
    if not baseline < ex or disclosed > datetime.now(SHANGHAI).date():
        raise ValueError("distribution crosses the frozen baseline or is not yet disclosed")
    official = store(db, ISSUER_SOURCE, SSE_HOST + issuer["notice_path"], [issuer],
                     dataset=DATASET, start=disclosed, end=ex)
    corroboration = store(db, PEER_SOURCE, PEER_URL, [peer], dataset=DATASET,
                          start=disclosed, end=ex)
    db.commit()
    receipts = {"issuer": official, "peer": corroboration}
    repository = CorporateActionRepository()
    existing = repository.list_for_symbols_date_range(db, symbols={SYMBOL}, start_date=ex,
                                                       end_date=ex)
    lineage = {
        "raw_snapshot_id": official["id"], "comparison_snapshot_id": corroboration["id"],
        "disclosed_on": str(disclosed),
    }
    expected = (record, pay, Decimal(issuer["cash_per_share"]), issuer["pdf_sha256"], lineage)
    native = db.connection().connection.driver_connection
    related = native.execute(
        """
        SELECT c.ex_date FROM market.corporate_action c
        LEFT JOIN raw.vendor_snapshot a
          ON a.id = TRY_CAST(json_extract_string(c.raw_payload, '$.raw_snapshot_id') AS BIGINT)
        WHERE c.symbol = ? AND (
            c.source_event_id = ? OR
            json_extract_string(a.raw_payload, '$.rows[0].notice_path') = ? OR
            json_extract_string(a.raw_payload, '$.rows[0].bytes_source_url') = ?
        )
        """, [SYMBOL, issuer["pdf_sha256"], issuer["notice_path"],
              SSE_HOST + issuer["notice_path"]],
    ).fetchall()
    if any(day != ex for day, in related):
        return {"status": "distribution_conflicts_with_market", "raw_receipts": receipts}
    if len(existing) == 1:
        prior = existing[0]
        if (prior.source_name, prior.action_type) == (ISSUER_SOURCE, "cash_dividend") and (
            prior.record_date, prior.payment_date, prior.cash_dividend, prior.source_event_id,
            prior.raw_payload,
        ) == expected:
            prior_id = prior.id
            release = confirm_release(db, prior_id, disclosed, ex)
            if release is None:
                return {"status": "distribution_visibility_unconfirmed", "action_id": prior_id,
                        "raw_receipts": receipts}
            return {"status": "distribution_reused", "action_id": prior_id,
                    "raw_receipts": {**receipts, "release": release}}
    if existing or db.scalar(select(DailyBar.id).where(
        DailyBar.symbol == SYMBOL, DailyBar.trade_date >= ex,
        DailyBar.adjust_type == "none", DailyBar.quality_status == "trusted",
    ).limit(1)) is not None:
        return {"status": "distribution_conflicts_with_market", "raw_receipts": receipts}
    if datetime.now(SHANGHAI) >= datetime.combine(ex, time(9, 15), tzinfo=SHANGHAI):
        return {"status": "distribution_missed_ex_open", "raw_receipts": receipts}
    required = {record, ex, pay}
    if TradingCalendarRepository().get_open_dates(db, exchange="SH", dates=required) != required:
        return {"status": "distribution_calendar_unavailable", "raw_receipts": receipts}
    action = CorporateAction(
        symbol=SYMBOL, ex_date=ex, action_type="cash_dividend", record_date=record,
        payment_date=pay, cash_dividend=expected[2], source_name=ISSUER_SOURCE,
        source_event_id=issuer["pdf_sha256"], raw_payload=lineage,
    )
    repository.add_many(db, [action])
    db.flush()
    if datetime.now(SHANGHAI) >= datetime.combine(ex, time(9, 15), tzinfo=SHANGHAI):
        db.rollback()
        return {"status": "distribution_missed_ex_open", "raw_receipts": receipts}
    action_id = action.id
    db.commit()
    release = confirm_release(db, action_id, disclosed, ex)
    if release is None:
        return {"status": "distribution_visibility_unconfirmed", "action_id": action_id,
                "raw_receipts": receipts}
    return {"status": "distribution_published", "action_id": action_id,
            "raw_receipts": {**receipts, "release": release}}


def _archive(row: tuple, source: str, cutoff: datetime) -> tuple[dict, str, datetime]:
    payload, digest, recorded_day, status, request, endpoint = row
    if not all((payload, digest, recorded_day, request, endpoint)) or status != "success":
        raise ValueError("approved distribution raw batch is missing or unsuccessful")
    payload, request = json.loads(payload), json.loads(request)
    observed = datetime.fromisoformat(request["observed_at_utc"])
    if (
        observed.utcoffset() is None or observed > cutoff
        or observed.astimezone(SHANGHAI).date() != recorded_day
        or request["response_sha256"] != digest
        or sha256(canonical_evidence(payload)).hexdigest() != digest
        or payload["symbol"] != SYMBOL or payload["endpoint"] != endpoint
        or len(payload["rows"]) != 1 or request["endpoint"] != endpoint
        or (source == PEER_SOURCE and endpoint != PEER_URL)
        or (source == RELEASE_SOURCE and endpoint != RELEASE_ENDPOINT)
    ):
        raise ValueError("approved distribution raw checksum or chronology does not match")
    return payload["rows"][0], digest, observed


def approved_distributions(connection, baseline: date, now: datetime, through: date | None) -> dict:
    rows = connection.execute(
        """
        SELECT c.id, c.ex_date, c.record_date, c.payment_date, c.cash_dividend, c.updated_at,
               c.action_type, c.source_name, c.source_event_id,
               json_extract_string(c.raw_payload, '$.disclosed_on'),
               a.raw_payload, a.row_hash, a.snapshot_date, ab.status, ab.request_params,
               json_extract_string(a.raw_payload, '$.endpoint'),
               p.raw_payload, p.row_hash, p.snapshot_date, pb.status, pb.request_params,
               json_extract_string(p.raw_payload, '$.endpoint'),
               r.raw_payload, r.row_hash, r.snapshot_date, rb.status, rb.request_params,
               json_extract_string(r.raw_payload, '$.endpoint')
        FROM market.corporate_action c
        LEFT JOIN raw.vendor_snapshot a
          ON a.id = TRY_CAST(json_extract_string(c.raw_payload, '$.raw_snapshot_id') AS BIGINT)
         AND a.dataset = ? AND a.source_name = ?
        LEFT JOIN raw.import_batch ab ON ab.id = a.batch_id
         AND ab.source_name = a.source_name AND ab.dataset = a.dataset
        LEFT JOIN raw.vendor_snapshot p
          ON p.id = TRY_CAST(json_extract_string(
              c.raw_payload, '$.comparison_snapshot_id'
          ) AS BIGINT)
         AND p.dataset = ? AND p.source_name = ?
        LEFT JOIN raw.import_batch pb ON pb.id = p.batch_id
         AND pb.source_name = p.source_name AND pb.dataset = p.dataset
        LEFT JOIN raw.vendor_snapshot r ON r.dataset = ? AND r.source_name = ?
          AND TRY_CAST(json_extract_string(r.raw_payload, '$.rows[0].action_id') AS BIGINT) = c.id
        LEFT JOIN raw.import_batch rb ON rb.id = r.batch_id
         AND rb.source_name = r.source_name AND rb.dataset = r.dataset
        WHERE c.symbol = ? AND c.ex_date > ? AND (? IS NULL OR c.ex_date <= ?)
        ORDER BY c.ex_date
        """,
        [DATASET, ISSUER_SOURCE, DATASET, PEER_SOURCE, DATASET, RELEASE_SOURCE,
         SYMBOL, baseline, through, through],
    ).fetchall()
    result = {}
    for row in rows:
        action_id, ex, record, pay, cash, published, kind, source, pdf_hash, disclosed, *raw = row
        try:
            if (
                not published or published > now
                or (kind, source) != ("cash_dividend", ISSUER_SOURCE)
            ):
                raise ValueError("market distribution has no eligible release")
            issuer, issuer_hash, _ = _archive(raw[:6], ISSUER_SOURCE, published)
            peer, peer_hash, _ = _archive(raw[6:12], PEER_SOURCE, published)
            release, release_hash, captured_at = _archive(raw[12:], RELEASE_SOURCE, now)
            visible = datetime.fromisoformat(release["market_visible_at"])
            if not (
                release["action_id"] == action_id and release["ex_date"] == str(ex)
                and published <= visible < datetime.combine(ex, time(9, 15), tzinfo=SHANGHAI)
                and visible <= captured_at <= now
            ):
                raise ValueError("distribution was not confirmed visible before the ex-date open")
            manifest = manifest_values({key: issuer[key] for key in MANIFEST_FIELDS})
            path = manifest["notice_path"]
            pdf = b64decode(issuer["pdf_base64"], validate=True)
            if (
                ex in result or (str(record), str(ex), str(pay), cash) != dividend_tuple(manifest)
                or disclosed != manifest["announced_date"] or pdf_hash != manifest["pdf_sha256"]
                or raw[5] != SSE_HOST + path or not CASH_TITLE.search(issuer["title"])
                or OTHER_ACTION.search(issuer["title"]) or not pdf.startswith(b"%PDF-")
                or sha256(pdf).hexdigest() != pdf_hash
                or not date.fromisoformat(disclosed) <= min(raw[2], raw[8])
            ):
                raise ValueError("market distribution conflicts with the archived issuer proof")
            check_issuer(manifest, issuer_text(pdf))
            check_peer(manifest, peer)
        except (InvalidOperation, KeyError, TypeError, ValueError) as error:
            raise ValueError(f"invalid reviewed distribution evidence on {ex}: {error}") from error
        result[ex] = {
            "path": path, "title": issuer["title"], "date": disclosed,
            "pdf_sha256": pdf_hash,
            "peer_notice_id": peer["index"]["ID"],
            "record_date": str(record), "payment_date": str(pay),
            "cash_per_share": manifest["cash_per_share"],
            "issuer_sha256": issuer_hash, "peer_sha256": peer_hash,
            "release_sha256": release_hash, "available_at": captured_at.astimezone(UTC).isoformat(),
            "ex_date": str(ex),
        }
    return result
