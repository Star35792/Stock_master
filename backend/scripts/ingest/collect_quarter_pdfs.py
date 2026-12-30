"""Bind one published full quarterly report to its catalogue and same-day mirror."""

import argparse
import base64
from collections import Counter
from datetime import UTC, datetime
from itertools import batched
from time import sleep

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.data_sources import issuer_filing as pdf, quarter_filing as source
from app.models.raw import ImportBatch
from scripts.ingest import (
    annual_evidence as store,
    annual_issuer_market as annual,
    collect_annual_evidence as archive,
    collect_quarter_directories as primary,
    collect_quarter_mirrors as mirror,
)

KIND = store.QUARTER_PDFS
RETRY = {"transport_error", "http_500", "http_502", "http_503", "http_504"}


def request(key, edition):
    s, year, q = key
    row, copy = edition.primary, edition.copy
    if (
        edition.status != "matched" or row is None or copy is None
        or row.symbol != s or source.period(row.title) != (year, q)
        or row.day != copy.item.day or not copy.full
        or copy.item.symbol != s or copy.item.year != year
        or source.period(copy.item.title) != (year, q)
        or copy.item.status != "original" or source.status(row.title) != "original"
    ):
        raise ValueError("unmatched quarter publication")
    pdf.check("eastmoney", copy.item.url)
    return store.Request("eastmoney", "original_quarter_filing", dict(
        plan=primary.PLAN, symbol=s, fiscal_year=year, quarter=q, announced=str(row.day),
        index_batch=edition.reference, index_article=row.article, index_org=row.issuer,
        index_title=row.title, mirror_batch=copy.batch, mirror_article=copy.item.article,
        mirror_title=copy.item.title, published_at=copy.item.published_at,
        url=copy.item.url, research_only=True,
    ), KIND)


def catalog():
    notices, p = primary.load()
    copies, m = mirror.load()
    if p["missing"] or m["missing_groups"]:
        raise ValueError("quarterly catalogue incomplete")
    keys = primary.targets(primary.universe())
    all_rows = {
        k: source.match(k, notices[k[0], k[2]], copies.get(k, ())) for k in keys
    }
    plans = {k: request(k, e) for k, e in all_rows.items() if e.status == "matched"}
    return all_rows, plans, dict(
        primary=p, copies=m, listed=len(keys),
        categories=Counter(e.status for e in all_rows.values()),
        requests_sha256=store.digest([(k, q.key) for k, q in sorted(plans.items())]),
        notice_changes=sum(e.invalidated is not None for e in all_rows.values()),
    )


def bind(plans, batches):
    found, failures, attempts, used = {}, {}, Counter(), 0
    for b in batches:
        meta = b.request_params
        obj = meta["request"]
        k = obj["symbol"], obj["fiscal_year"], obj["quarter"]
        req = store.Request(b.source_name, meta["kind"], obj, KIND)
        if plans.get(k) != req or req.key != meta["request_sha256"]:
            raise ValueError("foreign quarterly filing")
        attempts[k] += 1
        used += meta["bytes"]
        if b.status == "failed" and b.error_message:
            failures[b.id] = (k, b.error_message)
            continue
        if b.status != "success" or b.row_count != 1 or k in found:
            raise ValueError("repeated quarterly version or incomplete row")
        found[k] = b.id
    _, _, maximum, size = store._rules(KIND)
    return found, failures, attempts, [maximum-sum(attempts.values()), size-used]


def existing(plans):
    with annual._guard(), store.control() as con, Session(bind=con) as db:
        names = store.universe(db)
        if store.digest(names) != archive.UNIVERSE:
            raise ValueError("changed stock population")
        stmt = select(ImportBatch).where(ImportBatch.dataset == KIND)
        return names, bind(plans, db.scalars(stmt))


def directory():
    entries, plans, evidence = catalog()
    names, (found, failed, attempts, budget) = existing(plans)
    evidence.update(
        archived=len(found), pending=len(plans)-len(found),
        previous_errors=Counter(reason for _, reason in failed.values()),
        remaining_bytes=budget[1], remaining_receipts=budget[0],
    )
    retryable = {k for k in plans if k not in found and attempts[k] < 3}
    retryable.difference_update(k for k, code in failed.values() if code not in RETRY)
    todo = sorted(retryable, key=lambda k: (
        k[0] not in primary.PILOT, attempts[k] > 0, -k[1], k[2], k[0],
    ))
    return entries, plans, found, evidence, (names, todo, budget)


def documents(plans, found):
    """Yield authenticated receipts in bounded chunks. Do not parse under the lock."""
    if len(set(found.values())) != len(found) or not found.keys() <= plans.keys():
        raise ValueError("unexpected quarter receipt lookup")
    keys = {batch: k for k, batch in found.items()}
    for group in batched(sorted(keys), store.PDF_GROUP, strict=False):
        with annual._guard(), store.control() as con, Session(bind=con) as db:
            caps = list(store._captures(db, group, dataset=KIND))
        for batch, cap in caps:
            key = keys[batch]
            q = plans[key]
            if (
                cap.request != q or cap.error or cap.count != 1
                or str(cap.observed.astimezone(store.SH).date()) < q.params["announced"]
            ):
                raise ValueError("unverified quarterly evidence")
            yield key, batch, cap


def _capture(req):
    try:
        body = pdf.fetch(req.source, req.params["url"])
    except pdf.FilingError as exc:
        reason = f"http_{exc.status}" if exc.status else exc.reason
        return store.Capture(req, datetime.now(UTC), "", 0, reason)
    return store.Capture(req, datetime.now(UTC), base64.b64encode(body).decode("ascii"), 1)


def collect(*, persist=False, pilot=False, limit=None):
    if limit is not None and (type(limit) is not int or not 1 <= limit <= 1932):
        raise ValueError("positive quarterly filing limit required")
    _, plans, _, proof, (names, todo, budget) = directory()
    if pilot:
        todo = [k for k in todo if k[0] in primary.PILOT]
    print("quarterly originals", proof, "attemptable", len(todo), flush=True)
    if not persist or not todo:
        return
    buffer, pending, counts = archive._Buffer(), [], Counter()
    failures = 0
    try:
        for k in todo[:limit]:
            if budget[0] < 1 or budget[1] < 10_666_668:
                raise ValueError("quarterly filing retention budget exhausted")
            cap = _capture(plans[k])
            budget[0] -= 1
            budget[1] -= len(cap.raw)
            pending.append(cap)
            counts[cap.error or "received"] += 1
            if len(pending) == store.PDF_GROUP:
                buffer(pending, names)
                pending.clear()
            failures = failures+1 if cap.error else 0
            if failures >= 3 or (cap.error is not None and cap.error not in RETRY):
                print("pausing", k, dict(counts), flush=True)
                raise RuntimeError("quarterly provider stopped: " + cap.error)
            if sum(counts.values()) % 20 == 0:
                print("receipts", dict(counts), flush=True)
            sleep(4 if cap.error else .85)
    finally:
        try:
            if pending:
                buffer(pending, names)
        finally:
            buffer.flush(wait=True)
    print("quarterly receipts", dict(counts), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect", action="store_true")
    parser.add_argument("--pilot", action="store_true")
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    collect(persist=args.collect, pilot=args.pilot, limit=args.limit)
