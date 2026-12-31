"""Append bounded annual-statement evidence. No schema changes or current-row updates."""

import base64
import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from zoneinfo import ZoneInfo

from sqlalchemy import Numeric, case, func, or_, select
from sqlalchemy.orm import Session

from app.market.stock_board import StockBoard, stock_board
from app.models.market import Security
from app.models.raw import ImportBatch, RawVendorSnapshot
from app.repositories.raw import RawDailyBarImportRepository
from app.utils.duckdb_write_lock import duckdb_write_lock
from scripts.ingest.industry_etf_evidence import control, path

DATASET = "main_board_annual_evidence_v1"
CHECKS = "main_board_annual_statements_crosscheck_v1"
NOTICES = "main_board_annual_notice_pages_v1"
SUPPLEMENT = "main_board_annual_gap_receipts_v1"
MISSING = "main_board_annual_missing_f10_v1"
MIRROR = "main_board_annual_mirror_directory_v1"
DOCUMENTS = "main_board_annual_filing_pdfs_v1"
ALIASES = "main_board_annual_issuer_search_v1"
BAO = "main_board_annual_baostock_v1"
UNLISTED = "main_board_annual_delisting_pages_v1"
UNLISTED_PDF = "main_board_annual_delisting_pdf_v1"
CN_DIRECTORY = "main_board_annual_cninfo_index_v1"
CN_REPORTS = "main_board_annual_cninfo_reports_v1"
BANK_NOTES = "main_board_annual_bank_loan_notes_v1"
GINCOME = "main_board_annual_direct_profit_v1"
ATTRIBUTION = "main_board_annual_profit_attribution_v1"
PROFIT_NOTES = "main_board_annual_profit_notes_v1"
CASH_PLANS = "main_board_annual_cash_plan_checks_v1"
JINKE = "main_board_000656_20250912_restructuring_v1"
QUARTER_INDEX = "main_board_quarter_filing_directory_v1"
QUARTER_MIRRORS = "main_board_quarter_mirror_directory_v1"
QUARTER_PDFS = "main_board_quarter_filing_pdfs_v1"
HISTORICAL_TABLES = "ashare_period_statements_v1"
PDF_DATASETS = (DOCUMENTS, UNLISTED_PDF, BANK_NOTES, PROFIT_NOTES, JINKE, QUARTER_PDFS)
SOURCES = ("hithink_finance", "eastmoney")
SH = ZoneInfo("Asia/Shanghai")
MAX_BYTES = 200_000_000
MAX_REQUESTS = 1300
MAX_GROUP = 16
PDF_GROUP = 5


def _rules(dataset):
    """Separate byte, count and provider limits. Never expand the original collection."""
    if dataset == DATASET:
        return "fy1_", SOURCES, MAX_REQUESTS, MAX_BYTES
    if dataset == CHECKS:
        return "fc1_", ("eastmoney",), 360, 100_000_000
    if dataset == NOTICES:
        return "fn1_", ("sse", "szse"), 1050, 145_000_000
    if dataset == SUPPLEMENT:
        return "fg1_", ("hithink_finance",), 110, 10_000_000
    if dataset == MISSING:
        return "ff1_", ("eastmoney",), 1500, 160_000_000
    if dataset == MIRROR:
        return "fm1_", ("eastmoney",), 1200, 120_000_000
    if dataset == DOCUMENTS:
        providers = ("szse", "eastmoney", "cninfo", "sse", "cs", "stcn", "sina")
        return "fp1_", providers, 6300, 2_600_000_000
    if dataset == ALIASES:
        return "fa1_", ("sse", "eastmoney"), 460, 26_000_000
    if dataset == BAO:
        return "fb1_", ("baostock",), 9_600, 16_000_000
    if dataset == UNLISTED:
        return "fu1_", ("sse",), 12, 300_000
    if dataset == UNLISTED_PDF:
        return "fd1_", ("sse",), 8, 10_666_668
    if dataset == CN_DIRECTORY:
        return "fi1_", ("cninfo",), 3, 2_000_000
    if dataset == CN_REPORTS:
        return "fr1_", ("cninfo",), 1_600, 45_000_000
    if dataset == BANK_NOTES:
        # FY21–25 Agricultural Bank, five full reports and bounded retry receipts.
        return "fl1_", ("abchina",), 12, 85_000_000
    if dataset == GINCOME:
        return "fq1_", ("eastmoney",), 110, 32_000_000
    if dataset == ATTRIBUTION:
        return "ft1_", ("eastmoney",), 40, 1_000_000
    if dataset == PROFIT_NOTES:
        # Three FY25 reports to adjudicate all same-day three-vendor conflicts.
        return "fv1_", ("cninfo",), 9, 80_000_004
    if dataset == CASH_PLANS:
        return "fk1_", ("eastmoney",), 180, 14_000_000
    if dataset == QUARTER_INDEX:
        return "qi1_", ("cninfo",), 390, 36_000_000
    if dataset == QUARTER_MIRRORS:
        return "qm1_", ("eastmoney",), 350, 50_000_000
    if dataset == QUARTER_PDFS:
        return "qp1_", ("eastmoney", "szse", "cninfo"), 2350, 2_500_000_000
    if dataset == HISTORICAL_TABLES:
        return "hp1_", ("eastmoney",), 750, 175_000_000
    if dataset == JINKE:
        return "fj1_", ("cninfo", "szse", "eastmoney", "sina"), 6, 24_000_000
    raise ValueError("unknown annual raw dataset")


def _batch_size(dataset):
    if dataset == BANK_NOTES:
        return 2
    return PDF_GROUP if dataset in PDF_DATASETS else MAX_GROUP


def digest(value):
    return sha256(json.dumps(
        value, sort_keys=True, ensure_ascii=False, allow_nan=False, default=str,
        separators=(",", ":"),
    ).encode()).hexdigest()


def universe(db):
    # Include delisted stocks and later listings, independent of today's active flag.
    names = tuple(s for s in db.scalars(select(Security.symbol).where(
        Security.security_type == "stock", Security.list_date <= date(2026, 12, 25),
        or_(Security.delist_date.is_(None), Security.delist_date >= date(2021, 1, 18)),
    ).order_by(Security.symbol)) if stock_board(s) in (StockBoard.SH_MAIN, StockBoard.SZ_MAIN))
    if len(set(names)) != len(names) or not names or len(names) > 3600:
        raise ValueError("unexpected main-board universe")
    return names


@dataclass(frozen=True)
class Request:
    source: str
    kind: str
    params: dict
    dataset: str = DATASET

    @property
    def key(self):
        return digest((self.dataset, self.source, self.kind, self.params))


@dataclass(frozen=True)
class Capture:
    request: Request
    observed: datetime
    raw: str
    count: int
    error: str | None = None

    def packet(self):
        body = self.raw.encode("utf-8")
        pdf = self.request.dataset in PDF_DATASETS
        limit = 20_000_000 if self.request.dataset in (BANK_NOTES, PROFIT_NOTES) else 8_000_000
        max_rows = 10_000 if self.request.dataset == CN_DIRECTORY else 500
        _, sources, _, _ = _rules(self.request.dataset)
        if (
            self.request.source not in sources or self.observed.tzinfo is None
            or type(self.count) is not int or not 0 <= self.count <= max_rows
            or len(body) > (4*((limit+2)//3) if pdf else 2_000_000)
            or (not self.error and not self.raw)
        ):
            raise ValueError("invalid annual report capture")
        # Exclude vendor-generated request IDs and outer versions from the business key.
        if pdf:
            raw = base64.b64decode(body, validate=True)
            if self.error:
                if raw or self.count:
                    raise ValueError("store an error code only for an unusable PDF response")
            elif (
                self.count != 1 or not raw.startswith(b"%PDF-") or b"%%EOF" not in raw[-1024:]
                or len(raw) > limit or base64.b64encode(raw) != body
            ):
                raise ValueError("invalid issuer PDF")
            data = dict(pdf_sha256=sha256(raw).hexdigest(), pdf_bytes=len(raw))
        elif self.error:
            data = sha256(body).hexdigest()
        else:
            obj = json.loads(self.raw, parse_float=Decimal)
            if self.request.dataset == BAO:
                if (
                    not isinstance(obj, dict) or set(obj) != {"fields", "data"}
                    or type(obj["fields"]) is not list or type(obj["data"]) is not list
                    or len(obj["data"]) > 1 or len(body) > 4_096
                ):
                    raise ValueError("invalid BaoStock annual record")
                data, n = obj, len(obj["data"])
            elif self.request.source == SOURCES[0]:
                data = obj["data"]
                n = sum(len(g["item"]) for g in data["item"])
            else:
                if self.request.dataset == CN_DIRECTORY:
                    data = obj["stockList"]
                elif self.request.dataset in (CN_REPORTS, QUARTER_INDEX):
                    data = obj["announcements"]
                    if data is None and obj["totalAnnouncement"] == 0:
                        data = []
                elif self.request.dataset == ALIASES:
                    data = obj["result"] if self.request.source == "sse" else obj["data"]["list"]
                elif self.request.dataset in (NOTICES, UNLISTED):
                    data = obj["result" if self.request.source == "sse" else "data"]
                elif self.request.dataset in (MIRROR, QUARTER_MIRRORS):
                    data = obj["data"]["list"]
                elif self.request.dataset == MISSING:
                    data = (
                        [] if set(obj) == {"$types", "$type"} and obj["$type"] == "1"
                        and isinstance(obj["$types"], dict)
                        else obj["data"]
                    )
                else:
                    data = obj["result"]["data"]
                if not isinstance(data, list):
                    raise ValueError("expected annual page records")
                n = len(data)
            if self.count != n:
                raise ValueError("raw record count mismatch")
        return dict(
            scope="raw_only", pit_verified=False, request=self.request.params,
            kind=self.request.kind, request_sha256=self.request.key,
            observed_at_utc=self.observed.astimezone(UTC).isoformat(),
            content_sha256=digest((self.request.key, data, self.error)),
            response_sha256=sha256(body).hexdigest(), bytes=len(body),
            **(data if pdf else {}),
        )


def _captures(db, ids=None, *, dataset=DATASET):
    if dataset in PDF_DATASETS and (
        not ids or len(ids) > _batch_size(dataset) or len(set(ids)) != len(ids)
        or any(type(i) is not int or i < 1 for i in ids)
    ):
        raise ValueError("PDFs require a small explicit set of unique batch IDs")
    prefix, _, _, _ = _rules(dataset)
    link = RawVendorSnapshot.batch_id == ImportBatch.id
    if ids is not None:
        # DuckDB may build its hash table from *all* right-hand payloads when
        # only the left relation is filtered. Constrain both sides explicitly.
        # Keep foreign-dataset rows visible to the integrity check below.
        link = link & RawVendorSnapshot.batch_id.in_(ids)
    else:
        # Check mismatches on scalar columns before restricting large JSON to
        # this dataset. The final orphan count still covers every source row.
        mixed = select(RawVendorSnapshot.batch_id).join(ImportBatch, link).where(
            ImportBatch.dataset == dataset, RawVendorSnapshot.dataset.is_distinct_from(dataset),
        ).limit(1)
        if db.scalar(mixed) is not None:
            raise ValueError("foreign snapshot on annual batch")
        link = link & (RawVendorSnapshot.dataset == dataset)
    stmt = select(ImportBatch, RawVendorSnapshot, RawVendorSnapshot.batch_id).outerjoin(
        RawVendorSnapshot, link,
    ).where(ImportBatch.dataset == dataset).order_by(ImportBatch.id)
    if ids is not None:
        stmt = stmt.where(ImportBatch.id.in_(ids))
    seen, receipts = set(), set()
    for batch, row, joined in db.execute(stmt.execution_options(yield_per=32)):
        # A legacy CTAS table may lack a physical NOT NULL constraint. A
        # matching row with a null ORM key must not look like an empty failure.
        if row is None and joined is not None:
            raise ValueError("annual snapshot missing identifier")
        params = batch.request_params
        request = Request(batch.source_name, params["kind"], params["request"], dataset)
        stamp = datetime.fromisoformat(params["observed_at_utc"])
        field = "pdf_base64" if dataset in PDF_DATASETS else "response_json"
        if row is not None and (
            row.dataset != dataset or not isinstance(row.raw_payload, dict)
            or not isinstance(row.raw_payload.get(field), str)
        ):
            raise ValueError("foreign snapshot or missing annual evidence")
        raw = row.raw_payload[field] if row is not None else ""
        capture = Capture(request, stamp, raw, batch.row_count, batch.error_message)
        if (
            batch.id in seen or batch.batch_no != prefix + params["content_sha256"][:60]
            or batch.source_type != "api" or batch.finished_at is None
            or not stamp <= batch.started_at <= batch.finished_at
            or batch.status != ("failed" if capture.error else "success")
            or batch.accepted_count != (0 if capture.error else capture.count)
            or batch.rejected_count != (capture.count if capture.error else 0)
            or capture.packet() != params
            or (row is not None and (
                row.id in receipts or row.source_name != batch.source_name or row.dataset != dataset
                or row.snapshot_date != stamp.astimezone(SH).date()
                or row.row_hash != params["content_sha256"]
            ))
        ):
            raise ValueError("unverified annual evidence or batch metadata")
        seen.add(batch.id)
        if row is not None:
            receipts.add(row.id)
        yield batch.id, capture
    if ids is not None and seen != set(ids):
        raise ValueError("absent or foreign annual batch")
    if ids is None and len(receipts) != db.scalar(select(func.count()).select_from(
        RawVendorSnapshot,
    ).where(RawVendorSnapshot.dataset == dataset)):
        raise ValueError("orphan annual receipt")


def read(dataset=DATASET):
    if dataset in PDF_DATASETS:
        raise ValueError("read issuer PDFs only in bounded groups")
    with control() as conn, Session(bind=conn) as db:
        records = dict(_captures(db, dataset=dataset))
        names = universe(db)
    return names, records


def _append(db, captures: Iterable[Capture]):
    captures = tuple(captures)
    if len({c.request.dataset for c in captures}) != 1:
        raise ValueError("expected one nonempty annual dataset per transaction")
    dataset = captures[0].request.dataset
    if len(captures) > _batch_size(dataset):
        raise ValueError("unbounded raw group")
    prefix, _, max_requests, max_bytes = _rules(dataset)
    repo = RawDailyBarImportRepository()
    scope = ImportBatch.dataset == dataset
    stmt = select(ImportBatch.batch_no, ImportBatch.id).where(scope)
    if dataset == BAO:
        # Thousands of small stock-year requests. Do not decode the entire
        # receipt directory for every group of sixteen.
        keys = [prefix + c.packet()["content_sha256"][:60] for c in captures]
        stmt = stmt.where(ImportBatch.batch_no.in_(keys))
    prior = dict(db.execute(stmt).all())
    files = set()
    if dataset in PDF_DATASETS:
        meta = ImportBatch.request_params
        files = set(db.scalars(select(meta["pdf_sha256"].as_string()).where(
            ImportBatch.dataset.in_(PDF_DATASETS), meta["pdf_bytes"].as_integer() > 0,
        )))
    integral = func.json_type(ImportBatch.request_params, "$.bytes").in_(("BIGINT", "UBIGINT"))
    nbytes = case(
        (integral, ImportBatch.request_params["bytes"].as_string()),
    ).cast(Numeric(20, 0))
    used, verified, size = db.execute(select(
        func.count(), func.count(nbytes).filter(nbytes >= 0),
        func.coalesce(func.sum(nbytes), 0),
    ).select_from(ImportBatch).where(scope)).one()
    if used != verified:
        raise ValueError("invalid or missing stored receipt size")
    checked, saved = {}, []
    for c in captures:
        p = c.packet()
        key = prefix + p["content_sha256"][:60]
        if key in prior:
            checked[prior[key]] = p["content_sha256"]
            continue
        if dataset in PDF_DATASETS and not c.error:
            identity = p["pdf_sha256"]
            if identity in files:
                # No two routes may create copies of the same original. Keep a
                # different byte version separately, for explicit review.
                raise ValueError("duplicate original PDF under another request")
            files.add(identity)
        size += p["bytes"]
        if size > max_bytes or used + len(saved) >= max_requests:
            raise ValueError("annual evidence retention bound reached")
        batch = repo.create_batch(
            db, batch_no=key, source_name=c.request.source,
            source_type="api", dataset=dataset, request_params=p,
        )
        if c.raw:
            field = "pdf_base64" if dataset in PDF_DATASETS else "response_json"
            db.add(RawVendorSnapshot(
                batch_id=batch.id, source_name=c.request.source, dataset=dataset,
                snapshot_date=c.observed.astimezone(SH).date(),
                raw_payload={field: c.raw}, row_hash=p["content_sha256"],
            ))
        repo.finish_batch(
            db, batch, status="failed" if c.error else "success", row_count=c.count,
            accepted_count=0 if c.error else c.count, rejected_count=c.count if c.error else 0,
            error_message=c.error,
        )
        prior[key] = batch.id
        checked[batch.id] = p["content_sha256"]
        saved.append(batch.id)
    db.flush()
    db.expunge_all()
    reread = list(_captures(db, tuple(checked), dataset=dataset))
    if len(reread) != len(checked) or any(
        checked[i] != c.packet()["content_sha256"] for i, c in reread
    ):
        raise ValueError("annual raw receipt failed read-back")
    return saved


def append(captures, names):
    """One short transaction after all requests have completed, including failure receipts."""
    if not captures or len(captures) > _batch_size(captures[0].request.dataset):
        raise ValueError("invalid annual collection group")
    with duckdb_write_lock(
        path().parent / "duckdb_write.lock", timeout_seconds=0.5, poll_interval_seconds=.05,
    ):
        with control(write=True) as conn, Session(bind=conn, autoflush=False) as db, db.begin():
            if universe(db) != names:
                raise ValueError("security master changed during collection")
            return _append(db, captures)
