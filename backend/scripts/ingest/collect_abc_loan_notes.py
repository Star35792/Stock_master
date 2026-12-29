"""Same-day Agricultural Bank loan-note witnesses, never a replacement strategy source."""

import argparse
import base64
import json
from dataclasses import asdict
from datetime import UTC, datetime
from itertools import batched
from time import sleep

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.data_sources import abc_loan_notes as source, issuer_filing
from app.models.raw import ImportBatch
from scripts.ingest import (
    annual_evidence as store,
    annual_issuer_market as filings,
    collect_annual_evidence as archive,
)

KIND = store.BANK_NOTES


def _requests():
    with filings._guard(), store.control() as con, Session(bind=con) as db:
        names = store.universe(db)
        params = ImportBatch.request_params["request"]["symbol"].as_string()
        ids = tuple(db.scalars(select(ImportBatch.id).where(
            ImportBatch.dataset == store.DOCUMENTS, ImportBatch.status == "success",
            params == source.SYMBOL,
        )))
    if store.digest(names) != archive.UNIVERSE or source.SYMBOL not in names:
        raise ValueError("unexpected bank identity")
    found = {}
    for i, cap in filings._read(ids):
        entry = cap.request.params
        y = entry["fiscal_year"]
        if y not in source.EDITIONS:
            continue
        expected = source.EDITIONS[y]
        if (
            entry["symbol"] != source.SYMBOL or cap.request.kind != "issuer_annual_summary"
            or entry["announced"] != expected.day or y in found
        ):
            raise ValueError("the annual summary is not a unique same-day original")
        req = store.Request("abchina", "bank_consolidated_loan_notes", dict(
            symbol=source.SYMBOL, fiscal_year=y, announced=entry["announced"], summary_batch=i,
            exchange_id=entry["exchange_id"], summary_sha256=cap.packet()["pdf_sha256"],
            url=expected.url, edition=asdict(expected), research_only=True,
        ), KIND)
        found[y] = (req, cap.raw)
    if set(found) != set(source.EDITIONS):
        raise ValueError("missing Agricultural Bank summary")
    return names, found


def _stored(requests):
    available, failures, size = {}, {}, 0
    with filings._guard(), store.control() as con, Session(bind=con) as db:
        prior = tuple(db.scalars(select(ImportBatch).where(ImportBatch.dataset == KIND)))
        for row in prior:
            p = row.request_params
            y = p["request"]["fiscal_year"]
            if (
                y not in requests or p["request_sha256"] != requests[y][0].key
                or row.source_name != "abchina" or p["kind"] != requests[y][0].kind
                or p["request"] != requests[y][0].params
            ):
                raise ValueError("unexpected loan-note witness")
            size += p["bytes"]
            if row.status == "failed":
                failures[row.id] = row.error_message
            elif (
                row.status != "success" or row.row_count != 1 or y in available
                or p["pdf_sha256"] != source.EDITIONS[y].digest
            ):
                raise ValueError("changed or repeated bank edition")
            else:
                available[y] = row.id
    return available, failures, len(prior), size


def _body(group):
    with filings._guard(), store.control() as con, Session(bind=con) as db:
        result = dict(store._captures(db, group, dataset=KIND))
    if result.keys() != set(group):
        raise ValueError("incomplete bank loan notes")
    return result


def load(*, verify_tables=False):
    _, requests = _requests()
    existing, failures, _, _ = _stored(requests)
    if verify_tables and existing.keys() != requests.keys():
        raise ValueError("missing companion report")
    checked = {}
    for years in batched(sorted(existing), store._batch_size(KIND), strict=False):
        bodies = _body(tuple(existing[y] for y in years))
        for y in years:
            receipt = bodies[existing[y]]
            q, summary = requests[y]
            if (
                receipt.request != q or receipt.error
                or receipt.observed.astimezone(store.SH).date().isoformat() < source.EDITIONS[y].day
            ):
                raise ValueError("invalid bank report witness")
            body = base64.b64decode(receipt.raw, validate=True)
            source.verify_payload(body, y)
            checked[y] = dict(
                summary=q.params["summary_batch"], full=existing[y], bytes=len(body),
                summary_sha256=q.params["summary_sha256"], full_sha256=source.EDITIONS[y].digest,
                received=receipt.observed.isoformat(),
            )
            if verify_tables:
                from app.data_sources import bank_annual_full

                result = bank_annual_full.verify(
                    body, source.SYMBOL, y, base64.b64decode(summary, validate=True),
                )
                checked[y]["tables"] = asdict(result)
    return dict(
        research_only=True, pit_verified=False, automatic_promotion=False,
        diagnostic_only=True, strategy_input=False, editions=checked, failures=failures,
        complete=set(checked) == set(requests), evidence_sha256=store.digest(checked),
    )


def collect(*, persist=False):
    if not persist:
        return load()
    names, requests = _requests()
    existing, failures, used, total = _stored(requests)
    pending = sorted(set(requests) - set(existing))
    _, _, limit, capacity = store._rules(KIND)
    sizes = sum(4 * ((source.EDITIONS[y].size+2)//3) for y in pending)
    if used+len(pending) > limit or total+sizes > capacity:
        raise ValueError("bank notes exceed remaining budget")
    if any(x in ("http_403", "http_429") for x in failures.values()):
        raise ValueError("bank archive access denied or rate limited")
    for years in batched(pending, store._batch_size(KIND), strict=False):
        batch = []
        for year in years:
            q, _ = requests[year]
            sleep(1.5)
            try:
                raw = base64.b64encode(source.fetch(year)).decode("ascii")
            except issuer_filing.FilingError as exc:
                batch.append(store.Capture(q, datetime.now(UTC), "", 0, exc.reason))
                break
            batch.append(store.Capture(q, datetime.now(UTC), raw, 1))
        archive._save(batch, names)
        if batch[-1].error:
            break
    return load()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--collect", action="store_true")
    mode.add_argument("--verify-tables", action="store_true")
    opt = parser.parse_args()
    output = load(verify_tables=True) if opt.verify_tables else collect(persist=opt.collect)
    print(json.dumps(output, default=str, ensure_ascii=False))
    if not output["complete"]:
        raise SystemExit(1)
