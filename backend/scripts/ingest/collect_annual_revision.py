"""Compare three reviewed 600338.SH FY2023 filings. Only --persist writes raw evidence."""

import argparse
import json
import re
from base64 import b64decode, b64encode
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from unicodedata import normalize
from uuid import uuid4

import httpx
from pypdf import PdfReader
from sqlalchemy import or_, select

from app.models.raw import ImportBatch, RawVendorSnapshot
from app.repositories.raw import RawDailyBarImportRepository
from app.utils.duckdb_write_lock import duckdb_write_lock
from app.utils.trading_session import SHANGHAI
from scripts.ingest.collect_002013_exchange import Receipt, _control, _memory, _utc, digest

SYMBOL = "600338.SH"
SOURCE = "cninfo_600338"
RAW = "stock_annual_revision_600338_v1"
PREFIX = "annual600338"
MAX_BYTES = 4_937_256


@dataclass(frozen=True, slots=True)
class Document:
    role: str
    number: str
    path_date: date
    size: int
    pdf_sha256: str
    pages: int
    checks: tuple[tuple[int, str], ...]

    @property
    def url(self):
        return f"https://static.cninfo.com.cn/finalpage/{self.path_date}/{self.number}.PDF"


ISSUER = "西藏珠峰资源股份有限公司"
TITLE = "公司代码:600338公司简称:西藏珠峰" + ISSUER + "2023年年度报告"
PROFIT = "归属于上市公司股东的净利润"
CASH = "经营活动产生的现金流量净额"
UNIT = "单位:元币种:人民币"
DOCUMENTS = (
    Document(
        "original_report", "1219928355", date(2024, 4, 30), 3_949_194,
        "3c4c902eea2e0651bca09b90c01c5b234a5720b217c9b0bb35dcf691123a290c", 190,
        (
            (1, TITLE), (5, "主要会计数据" + UNIT), (6, "主要会计数据2023年2022年"),
            (6, PROFIT + "-213,706,707.08"), (6, CASH + "388,708,159.34"),
            (6, "总资产5,491,698,743.54"),
        ),
    ),
    Document(
        "correction_notice", "1220732174", date(2024, 7, 26), 268_090,
        "8a55f421a0eff730543e3689dd8eb85ace5213d1078a2eb3d807dd9d3a9763eb", 5,
        (
            (1, "证券代码:600338证券简称:西藏珠峰公告编号:2024-071"),
            (1, ISSUER + "关于公司2023年年度报告会计差错更正的公告"),
            (1, "2024年4月30日在上海证券交易所网站(www.sse.com.cn)披露了《2023年年度报告》"),
            (2, "资产总计5,491,698,743.54-1,806,682.375,489,892,061.17"),
            (2, "合并利润表报表项目的影响金额:单位:元"),
            (2, "净利润-219,742,251.32-1,643,354.65-221,385,605.97"),
            (2, "合并现金流量表项目的影响金额:单位:元"),
            (3, "报表项目更正前金额更正金额更正后金额"),
            (3, CASH + "388,708,159.3490,072,843.37298,635,315.97"),
            (3, "更正后2023年年度报告全文与摘要"), (5, "董事会2024年7月26日"),
        ),
    ),
    Document(
        "corrected_summary", "1220732166", date(2024, 7, 26), 719_972,
        "f3efb8a2107868782f82ffafa3214e69029261af2a2f72d5efe38cd4c7e49090", 10,
        (
            (1, TITLE + "摘要"), (5, UNIT + "2023年2022年"),
            (5, PROFIT + "-215,350,061.73"), (5, CASH + "298,635,315.97"),
            (5, "总资产5,489,892,061.17"),
        ),
    ),
)


def _download(doc):
    if doc not in DOCUMENTS:
        raise ValueError("unreviewed document")
    headers = {
        "Referer": "https://www.cninfo.com.cn/",
        "User-Agent": "StockMaster/1.0 (public filing check)",
        "Accept": "application/pdf", "Accept-Encoding": "identity",
    }
    with httpx.stream(
        "GET", doc.url, headers=headers, timeout=20, follow_redirects=False,
    ) as response:
        response.raise_for_status()
        if (
            response.status_code != 200 or str(response.url) != doc.url
            or response.headers.get("content-encoding", "identity") != "identity"
            or response.headers.get("content-length", str(doc.size)) != str(doc.size)
        ):
            raise ValueError("unexpected filing response")
        body = bytearray()
        for block in response.iter_raw(chunk_size=65_536):
            if len(body) + len(block) > doc.size:
                raise ValueError("oversized filing")
            body.extend(block)
    return bytes(body)


def _pages(doc, body):
    reader = PdfReader(BytesIO(body))
    if reader.is_encrypted or len(reader.pages) != doc.pages:
        raise ValueError("unexpected filing structure")
    return {
        i: re.sub(r"\s+", "", normalize("NFKC", reader.pages[i - 1].extract_text()))
        for i in {page for page, _ in doc.checks}
    }


def _packet(doc, body):
    # Do not parse bytes until the exact, reviewed hash and length match.
    if (
        len(body) != doc.size or not body.startswith(b"%PDF-")
        or sha256(body).hexdigest() != doc.pdf_sha256
    ):
        raise ValueError(f"unreviewed PDF for {doc.number}")
    pages = _pages(doc, body)
    if any(pages.get(i, "").count(term) != 1 for i, term in doc.checks):
        raise ValueError(f"unverified filing content for {doc.number}")
    return dict(
        symbol=SYMBOL, fiscal_year=2023, role=doc.role, source_id=doc.number,
        endpoint=doc.url, path_date=str(doc.path_date), pdf_sha256=doc.pdf_sha256,
        bytes=doc.size, pdf_base64=b64encode(body).decode("ascii"),
    )


def _capture():
    if sum(doc.size for doc in DOCUMENTS) > MAX_BYTES:
        raise ValueError("filing budget exceeded")
    captures = []
    for doc in DOCUMENTS:
        body = _download(doc)
        downloaded = datetime.now(UTC)
        captures.append((_packet(doc, body), downloaded))
    return captures


def _params(observed, captures):
    return dict(
        symbol=SYMBOL, fiscal_year=2023, scope="raw_only", observed_at_utc=observed.isoformat(),
        documents=[
            dict(
                source_id=doc.number, endpoint=doc.url, downloaded_at_utc=downloaded.isoformat(),
                response_sha256=digest(packet), pdf_sha256=doc.pdf_sha256,
            )
            for doc, (packet, downloaded) in zip(DOCUMENTS, captures, strict=True)
        ],
    )


def _read(db):
    batches = db.scalars(select(ImportBatch).where(ImportBatch.dataset == RAW).limit(2)).all()
    match = RawVendorSnapshot.dataset == RAW
    if batches:
        match = or_(match, RawVendorSnapshot.batch_id == batches[0].id)
    rows = db.scalars(select(RawVendorSnapshot).where(match).limit(len(DOCUMENTS) + 1)).all()
    if not batches and not rows:
        return None
    if len(batches) != 1 or len(rows) != len(DOCUMENTS):
        raise ValueError("incomplete or duplicate filing batch")
    batch = batches[0]
    params = batch.request_params
    if not isinstance(params, dict) or not isinstance(params.get("documents"), list):
        raise ValueError("invalid filing request")
    observed = _utc(params.get("observed_at_utc"))
    if (
        batch.id <= 0 or batch.source_name != SOURCE or batch.source_type != "api"
        or batch.status != "success" or batch.error_message is not None
        or batch.file_path is not None or len(params["documents"]) != len(DOCUMENTS)
        or (batch.row_count, batch.accepted_count, batch.rejected_count) != (3, 3, 0)
        or not re.fullmatch(rf"{PREFIX}_{observed:%Y%m%d%H%M%S}_[0-9a-f]{{8}}", batch.batch_no)
        or not batch.finished_at or not batch.started_at
        or not batch.started_at <= observed <= batch.finished_at <= datetime.now(UTC)
    ):
        raise ValueError("unverified filing batch")
    captures, receipts = [], []
    for doc, request in zip(DOCUMENTS, params["documents"], strict=True):
        matches = [
            r for r in rows if isinstance(r.raw_payload, dict)
            and r.raw_payload.get("source_id") == doc.number
        ]
        if len(matches) != 1 or not isinstance(request, dict):
            raise ValueError("invalid filing identity")
        row = matches[0]
        encoded = row.raw_payload.get("pdf_base64")
        downloaded = _utc(request.get("downloaded_at_utc"))
        if (
            row.id <= 0 or row.batch_id != batch.id or row.dataset != RAW
            or row.source_name != SOURCE
            or row.snapshot_date != observed.astimezone(SHANGHAI).date()
            or downloaded.astimezone(SHANGHAI).date() < doc.path_date
            or downloaded > batch.started_at or (captures and downloaded < captures[-1][1])
            or not isinstance(encoded, str) or len(encoded) != (doc.size + 2) // 3 * 4
        ):
            raise ValueError("unverified filing receipt")
        packet = _packet(doc, b64decode(encoded, validate=True))
        if row.raw_payload != packet or row.row_hash != digest(packet):
            raise ValueError("unverified filing payload")
        captures.append((packet, downloaded))
        receipts.append(Receipt(
            doc.number, row.id, batch.id, row.row_hash, doc.pdf_sha256,
            downloaded.isoformat(), observed.isoformat(),
            batch.finished_at.astimezone(UTC).isoformat(),
        ))
    if params != _params(observed, captures):
        raise ValueError("unverified filing parameters")
    return tuple(receipts)


def _append(db, captures):
    # Begin the DuckDB transaction before taking its local receipt timestamp.
    if previous := _read(db):
        return previous, True
    repository = RawDailyBarImportRepository()
    observed = datetime.now(UTC)
    batch = repository.create_batch(
        db, batch_no=f"{PREFIX}_{observed:%Y%m%d%H%M%S}_{uuid4().hex[:8]}",
        source_name=SOURCE, source_type="api", dataset=RAW,
        request_params=_params(observed, captures),
    )
    for packet, _ in captures:
        db.add(RawVendorSnapshot(
            batch_id=batch.id, dataset=RAW, source_name=SOURCE,
            snapshot_date=observed.astimezone(SHANGHAI).date(),
            raw_payload=packet, row_hash=digest(packet),
        ))
    repository.finish_batch(
        db, batch, status="success", row_count=3, accepted_count=3, rejected_count=0,
    )
    batch.finished_at = datetime.now(UTC)
    db.flush()
    db.expunge_all()
    return _read(db), False


def _change(before, after):
    delta = Decimal(after) - Decimal(before)
    return dict(before=before, after=after, after_minus_before=str(delta))


def _report(status, receipts):
    return dict(
        status=status, dataset=RAW, symbol=SYMBOL, fiscal_year=2023, currency="CNY",
        scope="raw_quality_diagnostic", research_only=True, pit_verified=False,
        first_disclosure_verified=False, pdf_bytes=sum(d.size for d in DOCUMENTS),
        documents=[
            dict(role=d.role, source_id=d.number, url=d.url, bytes=d.size, pdf_sha256=d.pdf_sha256,
                 pages_checked=sorted({page for page, _ in d.checks}))
            for d in DOCUMENTS
        ],
        receipts=[asdict(r) for r in receipts] if status != "dry_run" else [],
        # The cash-flow notice prints an unsigned reduction. Preserve it alongside signed deltas.
        operating_cash_flow=dict(
            **_change("388708159.34", "298635315.97"), notice_correction_column="90072843.37",
        ),
        net_profit_attributable_to_parent=_change("-213706707.08", "-215350061.73"),
        consolidated_net_profit_in_notice=_change("-219742251.32", "-221385605.97"),
        total_assets=_change("5491698743.54", "5489892061.17"),
    )


def collect(*, persist=False, verify_only=False):
    if type(persist) is not bool or type(verify_only) is not bool or (persist and verify_only):
        raise ValueError("choose one explicit mode")
    if persist or verify_only:
        with _control() as db:
            previous = _read(db)
        if previous:
            return _report("verified" if verify_only else "reused", previous)
        if verify_only:
            raise ValueError("missing raw filing evidence")
    captures = _capture()
    if not persist:
        with _memory(ImportBatch, RawVendorSnapshot) as db, db.begin():
            saved, _ = _append(db, captures)
            return _report("dry_run", saved)
    with duckdb_write_lock(timeout_seconds=10):
        with _control(write=True) as db:
            saved, reused = _append(db, captures)
        with _control() as db:
            if _read(db) != saved:
                raise ValueError("changed filing evidence after commit")
    return _report("reused" if reused else "stored", saved)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--persist", action="store_true", help="append three verified raw PDFs")
    modes.add_argument("--verify-only", action="store_true", help="offline, read-only validation")
    print(json.dumps(collect(**vars(parser.parse_args())), sort_keys=True))
