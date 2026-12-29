"""Verified in-memory market projection for annual issuer disclosures.

Two clocks are intentionally separate. A reconstructed original can be studied
after its issue date. A strict observation must also have been received and
verified locally before the close. The raw payloads stay in the evidence store.
"""

import base64
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from hashlib import sha256
from io import BytesIO
from itertools import batched
from types import MappingProxyType
from typing import TYPE_CHECKING
from unicodedata import normalize

from pypdf import PdfReader
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.data_sources import annual_legacy, annual_mirrors, annual_report_text as source
from app.models.raw import ImportBatch
from scripts.ingest import annual_evidence as store, annual_issuer as issuer

if TYPE_CHECKING:
    from app.data_sources.bank_annual_text import BankReport

VERSION = "issuer_original_annual_market_v1"
BANK_VERSION = "issuer_original_bank_market_v1"
BANK_CURRENT = ("parent_holder_net_profit", "npl_ratio", "provision_coverage")
CURRENT = ("revenue", "parent_holder_net_profit", "adjusted_parent_profit", "act_cash_flow_net")
COMPARABLE = ("parent_holder_net_profit", "act_cash_flow_net")


@dataclass(frozen=True, slots=True)
class Original:
    report: "source.Report | BankReport"
    batch_id: int
    sha256: str
    day: date
    received: date
    metadata: str


@dataclass(frozen=True, slots=True)
class Market:
    directory: Mapping
    originals: Mapping
    verified: date
    proof: dict
    _seal: str = field(init=False, repr=False)

    def __post_init__(self):
        object.__setattr__(self, "_seal", store.digest(self.proof))

    def verify(self):
        p = self.proof
        if (
            store.digest(p) != self._seal or p["version"] not in (VERSION, BANK_VERSION)
            or p["research_only"] is not True or p["ex_post"] is not True
            or p["automatic_promotion"] is not False or p["pit_verified"] is not False
            or store.digest(sorted(self.directory)) != p["scope_sha256"]
            or issuer.signature(self.directory) != p["directory"]["selection"]
            or _value_digest(self.originals) != p["values_sha256"]
            or not self.originals.keys() <= self.directory.keys()
        ):
            raise ValueError("changed issuer record, scope or proof")

    def status(self, symbol, day, *, strict=True):
        if type(day) is not date or type(strict) is not bool:
            raise ValueError("invalid disclosure decision")
        # A new filing displaces the old one even if its PDF failed verification.
        year = day.year - 1
        event = self.directory.get((symbol, year))
        if day.month <= 4 and (event is None or event.day is None or event.day >= day):
            year -= 1
            event = self.directory.get((symbol, year))
        if event is None or event.day is None:
            return "no_verified_notice", None
        if event.day >= day:
            return "not_yet_announced", None
        if event.invalidated is not None and event.invalidated < day:
            return "superseded", None
        if event.status != "matched":
            return event.status, None
        if any(q.params.get("audit_only_copy") for q in event.files):
            return "audit_only_copy", None
        origin = self.originals.get((symbol, year))
        if origin is None:
            return "no_verified_original", None
        if origin.day != event.day:
            raise ValueError("inconsistent notice date")
        if strict and max(self.verified, origin.received) >= day:
            return "not_verified_locally", None
        return "available", origin

    def observe(self, symbol, day):
        return self.status(symbol, day)[1]

    def reconstructed(self, symbol, day):
        return self.status(symbol, day, strict=False)[1]


def _metadata(body, day):
    """A later PDF timestamp is a veto. A missing timestamp proves nothing."""
    try:
        data = PdfReader(BytesIO(body)).metadata
        stamps = []
        for key in ("creation_date", "modification_date"):
            stamp = getattr(data, key, None)
            if stamp is not None:
                if stamp.tzinfo is not None:
                    stamp = stamp.astimezone(store.SH)
                stamps.append(stamp.date())
    except Exception:
        raise source.ReportError("invalid_metadata") from None
    if any(stamp > day for stamp in stamps):
        raise source.ReportError("later_pdf_timestamp")
    return "dated" if stamps else "undated"


def filing(event, cap):
    """Bind the exact PDF and dates before field-specific issuer and table checks."""
    request = cap.request
    quarantine = (
        request.kind == "quarantined_title_revision" and event.status == "unresolved_first_notice"
    )
    if (
        not quarantine and (event.status != "matched" or request.kind != "issuer_annual_summary")
        or event.day is None or not event.official_id
        or request.dataset != store.DOCUMENTS or request not in event.files
        or request.params["exchange_id"] != event.official_id
        or request.params["exchange_batch"] != event.official_batch
        or request.params["announced"] != str(event.day)
        or (request.params["symbol"], request.params["fiscal_year"]) != (event.symbol, event.year)
        or cap.error or cap.count != 1
    ):
        raise ValueError("issuer receipt not matched to a dated exchange notice")
    received = cap.observed.astimezone(store.SH).date()
    if received < event.day:
        raise ValueError("issuer receipt predates publication")
    body = base64.b64decode(cap.raw, validate=True)
    identity = sha256(body).hexdigest()
    if cap.packet()["pdf_sha256"] != identity:
        raise ValueError("altered issuer document")
    if quarantine:
        raise source.ReportError("unresolved_first_notice")
    # A complete newspaper page is useful for external verification but
    # never a standalone issuer table. Do not run the issuer parser on it.
    if request.source in ("cs", "stcn"):
        raise source.ReportError("newspaper_page_only")
    if request.params.get("approved_sha256", identity) != identity:
        raise source.ReportError("changed_reviewed_copy")
    metadata = _metadata(body, event.day)
    return body, identity, metadata, received


def _parse(event, batch, cap, *, bank=False):
    body, identity, metadata, received = filing(event, cap)
    request = cap.request
    company = request.params.get("legal_name")
    if bank:
        from app.data_sources import bank_annual_text

        if company:
            raise source.ReportError("unverified_bank_cover")
        report = bank_annual_text.parse(body, event.symbol, event.year)
        if report.basis != "group":
            raise source.ReportError("unverified_bank_basis")
    else:
        from app.data_sources import annual_group_summary

        pages = source.extract(body)
        old = request.params.get("historical_name")
        if old and not annual_legacy.has_name(pages, old):
            raise source.ReportError("wrong_historical_name")
        if company and company not in "".join(normalize("NFKC", pages.split("\f", 1)[0]).split()):
            raise source.ReportError("wrong_issuer_cover")
        review = request.params.get("review")
        approved = annual_mirrors.REVIEWED.get(request.params.get("article"))
        if review != approved:
            raise ValueError("changed issuer review")
        if review:
            if (
                identity != review["pdf_sha256"] or event.official_id != review["exchange_id"]
                or len(pages.rstrip("\f").split("\f")) != review["pages"]
            ):
                raise source.ReportError("changed_reviewed_copy")
            report = source.parse(pages, event.symbol, event.year, verified_unit=review["unit"])
        elif annual_group_summary.supports(event.symbol, event.year):
            # A dual-listed issuer can print parallel sets of accounts. Do not
            # fall back to the general table if the mainland basis is uncertain.
            report = annual_group_summary.parse(
                pages, event.symbol, event.year, announced=event.day,
            )
        else:
            report = source.parse_issuer(pages, event.symbol, event.year)
    if (report.symbol, report.year) != (event.symbol, event.year):
        raise ValueError("unmatched decoded annual report")
    return Original(report, batch, identity, event.day, received, metadata)


def _guard():
    # A Windows read-only connection also excludes writers. Coordinate the short
    # connection lifetimes only, never hold the writer lock for PDF extraction.
    return store.duckdb_write_lock(
        store.path().parent / "duckdb_write.lock", timeout_seconds=1200, poll_interval_seconds=.05,
    )


READ_BYTES = 60_000_000
READ_COUNT = 40


def _partition(groups, sizes):
    chunk, used = [], 0
    if len(set(groups)) != len(groups) or set(groups) != set(sizes):
        raise ValueError("missing or duplicate PDF headers")
    for i in groups:
        size = sizes[i]
        if type(size) is not int or not 0 < size <= 10_666_668:
            raise ValueError("unexpected PDF receipt size")
        if used + size > READ_BYTES or len(chunk) == READ_COUNT:
            yield tuple(chunk)
            chunk, used = [], 0
        chunk.append(i)
        used += size
    if chunk:
        yield tuple(chunk)


def _sizes(groups):
    column = ImportBatch.request_params["bytes"].as_integer()
    with _guard(), store.control() as con, Session(bind=con) as db:
        return dict(db.execute(select(ImportBatch.id, column).where(
            ImportBatch.dataset == store.DOCUMENTS, ImportBatch.id.in_(groups),
        )).all())


def _read(groups):
    # Reuse a short connection across queries of at most five documents. Cap
    # prefetched base64 bytes as well as the count. Never parse under the lock.
    if not groups:
        return
    sizes = _sizes(groups)
    for chunk in _partition(groups, sizes):
        records = {}
        with _guard(), store.control() as con, Session(bind=con) as db:
            for ids in batched(chunk, store.PDF_GROUP, strict=False):
                for i, cap in store._captures(db, ids, dataset=store.DOCUMENTS):
                    if i not in ids or i in records or sizes[i] != len(cap.raw):
                        raise ValueError("PDF differs from bounded receipt manifest")
                    records[i] = cap
        if records.keys() != set(chunk):
            raise ValueError("missing or extra issuer receipts")
        for i in chunk:
            yield i, records.pop(i)


def _value_digest(originals):
    return store.digest([(k, asdict(o)) for k, o in sorted(originals.items())])


def _verify(directory, good, *, progress=None, bank=False):
    ids, originals, issues = {}, {}, {}
    checks, channels, metadata = [], Counter(), Counter()
    for key, event in sorted(directory.items()):
        batches = good.get(key, ())
        if len(batches) != 1:
            issues[key] = (
                "multiple_originals" if batches
                else "uncollected" if event.files else event.status
            )
            continue
        if batches[0] in ids:
            raise ValueError("reused PDF across company years")
        ids[batches[0]] = key
    for i, cap in _read(tuple(sorted(ids))):
        key = ids[i]
        channels[cap.request.source] += 1
        try:
            origin = _parse(directory[key], i, cap, bank=bank)
        except source.ReportError as exc:
            issues[key] = exc.reason
        else:
            metadata[origin.metadata] += 1
            originals[key] = origin
        checks.append((
            i, key, cap.packet()["pdf_sha256"], cap.observed.isoformat(),
            cap.request.key, issues.get(key),
        ))
        if progress and (len(checks) % 25 == 0 or len(checks) == len(ids)):
            progress(len(checks), len(ids), len(originals), Counter(issues.values()))
    if len(originals) + len(issues) != len(directory):
        raise ValueError("incomplete annual filing review")
    current = BANK_CURRENT if bank else CURRENT
    complete = sum(all(getattr(o.report, f) is not None for f in current)
                   for o in originals.values())
    comparable = sum(
        all(getattr(o.report, prefix+f) is not None
            for f in BANK_CURRENT for prefix in ("", "prior_"))
        for o in originals.values()
    ) if bank else sum(
        all(getattr(o.report, f) is not None for f in CURRENT)
        and all(o.report.prior.get(t, {}).get(f) is not None
                for t in (y-1, y-2) for f in COMPARABLE)
        for (_, y), o in originals.items()
    )
    report = dict(
        successful_keys=len(good), quarantined_versions=sum(len(v) > 1 for v in good.values()),
        archived_title_revisions=sum(
            e.status == "unresolved_first_notice" and bool(e.files) and k in good
            for k, e in directory.items()
        ),
        checked=len(checks), channels=dict(channels), parsed=len(originals),
        metadata=dict(metadata), current_complete=complete, comparable_complete=comparable,
        issues=dict(sorted(Counter(issues.values()).items())),
        issues_sha256=store.digest(sorted(issues.items())),
        receipts_sha256=store.digest(checks),
        values_sha256=_value_digest(originals),
        earliest_receipt=str(min((o.received for o in originals.values()), default="")),
    )
    return originals, issues, report


def load(keys, *, progress=None, bank=False):
    """Return authenticated evidence plus a separate, key-addressable gap register."""
    keys = tuple(sorted(keys))
    if type(bank) is not bool:
        raise ValueError("explicit bank profile required")
    if bank:
        from scripts.research import bank_stock_scope
        if store.digest(keys) != bank_stock_scope.KEYS:
            raise ValueError("unverified bank coverage")
    with _guard():
        directory, index = issuer.catalog(keys)
        _, _, good, failures = issuer.existing(directory)
    originals, issues, details = _verify(directory, good, progress=progress, bank=bank)
    proof = dict(
        version=BANK_VERSION if bank else VERSION,
        research_only=True, ex_post=True, pit_verified=False,
        automatic_promotion=False, stock_years=len(keys), scope_sha256=store.digest(keys),
        directory=index, errors=dict(failures), **details,
    )
    return Market(
        MappingProxyType(directory), MappingProxyType(originals),
        datetime.now(store.SH).date(), proof,
    ), issues
