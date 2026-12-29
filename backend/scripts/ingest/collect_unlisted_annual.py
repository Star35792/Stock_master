"""Verify reviewed SSE delisting filings. Default is offline, --preview never opens a DB."""

import argparse
import base64
import json
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from itertools import batched
from time import sleep

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.data_sources import unlisted_annual as src
from app.models.raw import ImportBatch, RawVendorSnapshot
from scripts.ingest import (
    annual_evidence as store,
    collect_annual_evidence as annual,
    collect_annual_missing as gaps,
)


def _directory_requests(pages):
    return {
        f"page_{p}": store.Request(
            "sse", "delisting_directory", {"url": src.QUERY, "query": src.params(p)},
            store.UNLISTED,
        )
        for p in pages
    }


DIRECTORY = _directory_requests(src.PAGES)
PDF = store.Request("sse", "annual_report", {
    "symbol": src.SYMBOL, "year": src.YEAR, "url": src.PDF, "disclosed": src.DISCLOSED,
    "directory_requests": [q.key for q in DIRECTORY.values()],
}, store.UNLISTED_PDF)
REQUESTS = {**DIRECTORY, "pdf": PDF}
SUPPLEMENT_DIRECTORY = _directory_requests(src.SUPPLEMENT_PAGES)
SUMMARIES = {
    symbol: store.Request("sse", "annual_summary", {
        "symbol": symbol, "year": src.YEAR, "url": ed.url, "disclosed": ed.disclosed,
        "directory_requests": [SUPPLEMENT_DIRECTORY[f"page_{p}"].key for p in ed.directory_pages],
    }, store.UNLISTED_PDF)
    for symbol, ed in src.SUPPLEMENTS.items()
}
SUPPLEMENT_REQUESTS = {**SUPPLEMENT_DIRECTORY, **SUMMARIES}
_ALL = {**REQUESTS, **SUPPLEMENT_REQUESTS}


def _read():
    with store.control() as con, Session(bind=con) as db:
        names = store.universe(db)
        if store.digest(names) != annual.UNIVERSE or src.SYMBOL not in names:
            raise ValueError("unexpected historical main-board population")
        records = []
        for dataset in (store.UNLISTED, store.UNLISTED_PDF):
            bound = store._rules(dataset)[2]
            ids = tuple(db.scalars(select(ImportBatch.id).where(
                ImportBatch.dataset == dataset,
            ).order_by(ImportBatch.id).limit(bound + 1)))
            if len(ids) > bound:
                raise ValueError("excess delisted filing receipts")
            group = store.PDF_GROUP if dataset == store.UNLISTED_PDF else store.MAX_GROUP
            rows = [
                pair for batch in batched(ids, group, strict=False)
                for pair in store._captures(db, batch, dataset=dataset)
            ]
            snapshots = db.scalar(select(func.count()).select_from(RawVendorSnapshot).where(
                RawVendorSnapshot.dataset == dataset,
            ))
            if len(ids) != len(rows) or snapshots != sum(bool(c.raw) for _, c in rows):
                raise ValueError("orphan delisted filing evidence")
            records.extend(rows)
    return names, records


def _read_scope(supplement):
    def locked_read():
        with store.duckdb_write_lock(
            store.path().parent / "duckdb_write.lock",
            timeout_seconds=600, poll_interval_seconds=0.1,
        ):
            return _read()

    names, records = gaps._read(locked_read)
    if supplement and not src.SUPPLEMENTS.keys() <= set(names):
        raise ValueError("supplement outside historical main-board population")
    return names, records


def _directory(symbol, pages):
    if symbol == src.SYMBOL:
        return src.directory(pages) if set(src.PAGES) <= pages.keys() else {}
    needed = src.SUPPLEMENTS[symbol].directory_pages
    if set(needed) <= pages.keys():
        return src.summary_directory(symbol, {p: pages[p] for p in needed})
    return {}


def _proof(symbol, pages, good):
    proof = _directory(symbol, pages)
    key = "pdf" if symbol == src.SYMBOL else symbol
    if key not in good:
        return proof
    if not proof:
        raise ValueError("delisted filing without verified directory")
    body = base64.b64decode(good[key][1].raw, validate=True)
    proof.update(pdf_sha256=sha256(body).hexdigest(), pdf_bytes=len(body))
    if symbol == src.SYMBOL:
        proof.update(
            statements=src.SECTIONS, amounts=src.parse_pdf(body), currency="CNY", unit="元",
            issuer=src.ISSUER, audit_id=src.AUDIT_ID, audit_date=src.AUDIT_DATE,
            audit_opinion=src.OPINION, blank_fields=["financing_cash_flow_net", "exchange_effect"],
        )
    else:
        proof.update(src.parse_summary(symbol, body))
    return proof


def _verified(records, *, supplement=False):
    requests = SUPPLEMENT_REQUESTS if supplement else REQUESTS
    wanted = {q.key: key for key, q in _ALL.items()}
    good, errors = {}, []
    for batch, cap in records:
        key = wanted.get(cap.request.key)
        if key is None or cap.request != _ALL[key]:
            raise ValueError("unexpected delisted filing request")
        packet = cap.packet()
        if key not in requests:
            continue
        if cap.error:
            errors.append(dict(batch=batch, key=key, error=cap.error))
            continue
        if key in good:
            raise ValueError("multiple delisted filing revisions require review")
        observed = cap.observed.astimezone(store.SH).date().isoformat()
        if cap.request.dataset == store.UNLISTED_PDF:
            if observed < cap.request.params["disclosed"]:
                raise ValueError("observation predates disclosure")
        good[key] = (batch, cap, packet)
    pages = {}
    for p in src.SUPPLEMENT_PAGES if supplement else src.PAGES:
        key = f"page_{p}"
        if key in good:
            cap = good[key][1]
            pages[p] = cap.raw
            _, rows = src.parse_page(cap.raw, p)
            if cap.observed.astimezone(store.SH).date().isoformat() < max(
                row["DISCLOSE_DATE"] for row in rows
            ):
                raise ValueError("observation predates disclosure")
    missing = [key for key in requests if key not in good]
    report = dict(
        scope="raw_only", research_only=True, pit_verified=False, strategy_eligible=False,
        eastmoney_replacement=False, year=src.YEAR, complete=not missing, missing=missing,
        errors=errors,
        receipts={key: dict(
            batch=i, rows=c.count, bytes=packet["bytes"], observed_at=packet["observed_at_utc"],
            request_sha256=c.request.key, response_sha256=packet["response_sha256"],
        ) for key, (i, c, packet) in good.items()},
    )
    if supplement:
        report["issuers"] = {
            symbol: dict(symbol=symbol, complete=symbol in good, **_proof(symbol, pages, good))
            for symbol in src.SUPPLEMENTS
        }
    else:
        proof = _proof(src.SYMBOL, pages, good)
        report.update(
            symbol=src.SYMBOL, disclosed=src.DISCLOSED if proof else None,
            url=src.PDF if proof else None, **proof,
        )
    return report, pages


def load(*, supplement=False):
    """Reread retained pages and originals. No HTTP and no strategy-facing writes."""
    return _verified(_read_scope(supplement)[1], supplement=supplement)[0]


def crosscheck(report, references):
    """Compare to supplied (symbol, year) -> GapMarket.lookup rows, without querying any DB.

    The three Eastmoney channels remain one supplier. A numeric match is diagnostic only.
    Neither parent equity nor adjusted parent profit substitutes for its consolidated peer.
    """
    if (
        report["year"] != src.YEAR or report["scope"] != "raw_only"
        or report["pit_verified"] or report["strategy_eligible"]
        or report["issuers"].keys() != src.SUPPLEMENTS.keys()
    ):
        raise ValueError("expected isolated FY2020 summary evidence")
    fields = {
        "assets_total": "balance", "parent_holder_net_profit": "income",
        "basic_eps": "income", "act_cash_flow_net": "cash_flow",
    }
    compared = {}
    for symbol, item in report["issuers"].items():
        if not item["complete"]:
            compared[symbol] = {"status": "missing_summary"}
            continue
        if (
            item["symbol"] != symbol or item["pdf_sha256"] != src.SUPPLEMENTS[symbol].sha256
            or item["document_kind"] != "annual_summary"
        ):
            raise ValueError("different archive identity")
        row = references.get((symbol, src.YEAR))
        if row is None:
            compared[symbol] = {"status": "missing_reference"}
            continue
        if row["symbol"] != symbol or row["year"] != src.YEAR or not row["diagnostic_only"]:
            raise ValueError("different reference identity")
        channels = {}
        for path in ("hithink", "dmsk", "summary", "f10"):
            source = "eastmoney" if path in ("dmsk", "summary") else path
            checks = {}
            for field, kind in fields.items():
                target = row[path].get(field)
                invalid = (source, "summary" if path == "summary" else kind)
                if target is None:
                    reason = "missing"
                elif invalid in row["blocked_tables"]:
                    reason = "blocked_table"
                elif path != "hithink" and "issuer_conflict" in row["issues"]:
                    reason = "issuer_conflict"
                elif path != "hithink" and row["states"][field]["same_source"] == "mismatch":
                    reason = "same_source_conflict"
                elif item["quarter_sum_minus_annual"].get(field):
                    reason = "inconsistent_summary"
                else:
                    value = item["amounts"][field]
                    if any(
                        not isinstance(v, Decimal) or not v.is_finite() for v in (target, value)
                    ):
                        raise ValueError("expected finite decimal amounts")
                    checks[field] = dict(
                        status="numeric_match" if target == value else "numeric_difference",
                        summary_minus_reference=value - target,
                    )
                    continue
                checks[field] = {"status": reason}
            channels[path] = checks
        compared[symbol] = dict(status="diagnostic_only", channels=channels)
    return dict(
        year=src.YEAR, diagnostic_only=True, independent_confirmation=False,
        strategy_eligible=False, issuers=compared,
    )


def _capture(q, pages, *, supplement=False):
    raw, count, body = "", 0, None
    try:
        if q.dataset == store.UNLISTED:
            p = q.params["query"]["pageHelp.pageNo"]
            raw = src.fetch_page(p)
            _, rows = src.parse_page(raw, p)
            count = len(rows)
            combined = {**pages, p: raw}
            for symbol in src.SUPPLEMENTS if supplement else (src.SYMBOL,):
                _directory(symbol, combined)
            pages[p] = raw
        else:
            symbol = q.params["symbol"]
            if not _directory(symbol, pages):
                raise src.ArchiveError("incomplete_archive")
            if symbol == src.SYMBOL:
                body = src.fetch_pdf()
                src.parse_pdf(body)
            else:
                body = src.fetch_summary(symbol)
                src.parse_summary(symbol, body)
            raw, count = base64.b64encode(body).decode("ascii"), 1
    except src.ArchiveError as exc:
        reason = str(exc) if body is None else f"{exc}:{sha256(body).hexdigest()}"
        return store.Capture(q, datetime.now(UTC), raw, count, reason)
    return store.Capture(q, datetime.now(UTC), raw, count)


def _budget(records, missing):
    for dataset in (store.UNLISTED, store.UNLISTED_PDF):
        _, _, limit, size = store._rules(dataset)
        prior = [c for _, c in records if c.request.dataset == dataset]
        needed = [key for key in missing if _ALL[key].dataset == dataset]
        if dataset == store.UNLISTED:
            required = len(needed) * src.PAGE_BYTES
        else:
            sizes = (src.PDF_BYTES if k == "pdf" else src.SUPPLEMENTS[k].size for k in needed)
            required = sum(4 * ((n + 2) // 3) for n in sizes)
        if (
            len(prior) + len(needed) > limit
            or sum(len(c.raw.encode()) for c in prior) + required > size
        ):
            raise ValueError("insufficient delisted filing budget")


def collect(*, persist=False, preview=False, supplement=False):
    """Stop on first failure. Successful receipts survive a partial run and are never re-fetched."""
    if preview and persist:
        raise ValueError("choose either preview or persisted collection")
    if not preview and not persist:
        return load(supplement=supplement)
    names, records = ((), []) if preview else _read_scope(supplement)
    initial, pages = _verified(records, supplement=supplement)
    if initial["complete"]:
        return initial
    _budget(records, initial["missing"])
    groups = (SUPPLEMENT_DIRECTORY, SUMMARIES) if supplement else (DIRECTORY, {"pdf": PDF})
    for group in groups:
        pending = []
        for key, q in group.items():
            if key in initial["missing"]:
                if pending or q.dataset == store.UNLISTED_PDF:
                    sleep(0.6)
                pending.append(_capture(q, pages, supplement=supplement))
                if pending[-1].error:
                    break
        if pending:
            if preview:
                records.extend((None, c) for c in pending)
            else:
                annual._save(pending, names, wait=True)
            if pending[-1].error:
                break
    if preview:
        return dict(_verified(records, supplement=supplement)[0], preview=True)
    return load(supplement=supplement)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--preview", action="store_true", help="network only, no database access")
    mode.add_argument("--collect", action="store_true", help="append missing raw receipts")
    parser.add_argument("--supplement", action="store_true", help="only the three FY2020 summaries")
    args = parser.parse_args()
    result = collect(preview=args.preview, persist=args.collect, supplement=args.supplement)
    print(json.dumps(result, default=str, ensure_ascii=False, indent=2))
    if not result["complete"]:
        raise SystemExit(1)
