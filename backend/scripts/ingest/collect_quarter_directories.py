"""First and third quarter catalogues for the pre-existing B and V shortlist only."""

import argparse
import json
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime
from itertools import batched
from time import sleep

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.data_sources import cninfo_annual as portal
from app.models.market import Security
from scripts.ingest import (
    annual_evidence as store,
    annual_issuer_market as market,
    collect_annual_cash_history as frozen,
    collect_annual_evidence as archive,
    collect_cninfo_annual as prior,
)

PLAN = "20261228-2223-pure-stock-quarterly-scope"
CODES = "e882e55a7dfd6cdc5fd071120675dd79a48002350a4f855171ed0d22626d160c"
DATES = "e0cb2549072be4846bd8ba8fc1e14340f71c70fbe8a443aa2113fa6289a34821"
CAT = {1: "category_yjdbg_szsh", 3: "category_sjdbg_szsh"}
START = date(2020, 1, 1)
END = date(2026, 12, 25)
PILOT = frozen.PILOT
DATA = store.QUARTER_INDEX
MAX_ATTEMPTS = 3
RETRY = {"transport_error", "http_500", "http_502", "http_503", "http_504"}
DENIED = {"rate_limited", "http_401", "http_403", "http_407", "http_429", "http_451"}


def reason(error):
    if error and error.startswith(("attempt_2:", "attempt_3:")):
        return error.split(":", 1)[1]
    return error


def numbered(cap, previous):
    """A repeated empty failure otherwise hashes to the first receipt forever."""
    if not 0 <= previous < MAX_ATTEMPTS:
        raise ValueError("quarterly attempts exhausted")
    if not cap.error or not previous:
        return cap
    return replace(cap, error=f"attempt_{previous+1}:{cap.error}")


def require_access(errors):
    for error in errors:
        # The old mirror client collapsed HTTP refusals into source_error.
        if reason(error) in DENIED | {"source_error"}:
            raise RuntimeError(f"quarterly collection blocked by prior refusal: {error}")


def retry_counts(records):
    failures = [c for c in records.values() if c.error]
    require_access(c.error for c in failures)
    counts = Counter(c.request.key for c in failures)
    for c in failures:
        if reason(c.error) not in RETRY:
            counts[c.request.key] = MAX_ATTEMPTS
    return counts


@contextmanager
def receipt_group(buffer, names):
    """Hand off the received prefix even if a later request cannot start."""
    receipts = []
    try:
        yield receipts
    finally:
        if receipts:
            buffer(receipts, names)


def universe():
    symbols = frozen.targets()
    with market._guard(), store.control() as con, Session(bind=con) as db:
        values = db.execute(select(
            Security.symbol, Security.list_date, Security.delist_date,
        ).where(Security.symbol.in_(symbols)).order_by(Security.symbol)).all()
    periods = [(s, str(a), str(b)) for s, a, b in values]
    if store.digest(symbols) != CODES or store.digest(periods) != DATES:
        raise ValueError("changed quarterly listing dates or target companies")
    return {s: (a, b) for s, a, b in values}


def targets(listings):
    return tuple(
        (s, y, q) for s, (a, b) in sorted(listings.items()) for y in range(2020, 2027)
        for q in CAT if a <= date(y, 3*q, 31 if q == 1 else 30)
        and (not b or b >= date(y, 3*q, 31 if q == 1 else 30))
    )


def request(symbol, org, quarter, page, index):
    if type(quarter) is not int or quarter not in CAT:
        raise ValueError("unplanned quarter")
    form = portal.form(symbol, org, page, page_size=portal.CURRENT_PAGE)
    form.update(category=CAT[quarter], seDate=f"{START}~{END}")
    return store.Request(
        "cninfo", "quarterly_announcements", dict(
            plan=PLAN, symbol=symbol, org=org, quarter=quarter, index=index,
            url=portal.ARCHIVE, form=form,
        ), DATA,
    )


def _bind(batch, cap, index, orgs):
    q = cap.request
    try:
        obj = q.params
        s, t, p = obj["symbol"], obj["quarter"], int(obj["form"]["pageNum"])
        if request(s, orgs[s], t, p, index) != q:
            raise ValueError("changed quarterly query")
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("unexpected quarterly request") from exc
    if cap.error:
        return (s, t), p, None
    total, notices = portal.parse(cap.raw, s, orgs[s], p, page_size=portal.CURRENT_PAGE)
    if cap.count != len(notices) or any(
        not START <= r.day <= END or r.day > cap.observed.astimezone(store.SH).date()
        for r in notices
    ):
        raise ValueError("unexpected quarterly notice count/date")
    return (s, t), p, (batch, total, notices)


def review(orgs, index, records):
    pages = defaultdict(dict)
    failures = {}
    for batch, cap in records.items():
        key, page, value = _bind(batch, cap, index, orgs)
        if value is None:
            failures[batch] = cap.error
            continue
        if page in pages[key]:
            raise ValueError("duplicate quarterly catalogue version")
        pages[key][page] = value
    todo, linked = [], {}
    for s, org in sorted(orgs.items(), key=lambda e: (e[0] not in PILOT, e[0])):
        for t in CAT:
            partial = pages[s, t]
            if set(partial) != set(range(1, len(partial)+1)):
                raise ValueError("a quarterly page is missing")
            raw_pages = [records[partial[i][0]].raw for i in sorted(partial)]
            if raw_pages:
                total, blocks = portal.prefix(raw_pages, s, org, page_size=portal.CURRENT_PAGE)
                if sum(map(len, blocks)) == total:
                    linked[s, t] = tuple(
                        (partial[p][0], row) for p, block in enumerate(blocks, 1) for row in block
                    )
                    continue
            todo.append(request(s, org, t, len(partial)+1, index))
    proof = dict(
        plan=PLAN, research_only=True, diagnostic_only=True, pit_verified=False,
        expected=2*len(orgs), complete=len(linked), failures=failures,
        articles=sum(len(v) for v in linked.values()), pages=len(records)-len(failures),
        missing=len(todo), receipts_sha256=store.digest([
            (i, c.request.key, c.packet()["response_sha256"], c.error)
            for i, c in sorted(records.items())
        ]),
    )
    return linked, todo, proof


def _acquire(client, req):
    raw, stamp = "", datetime.now(UTC)
    s, org = req.params["symbol"], req.params["org"]
    p = int(req.params["form"]["pageNum"])
    try:
        raw = portal.fetch(client, req.params["form"])
        stamp = datetime.now(UTC)
        _, rows = portal.parse(raw, s, org, p, page_size=portal.CURRENT_PAGE)
        return store.Capture(req, stamp, raw, len(rows))
    except portal.SourceError as exc:
        return store.Capture(req, stamp, raw, 0, exc.reason)
    except (KeyError, ValueError, TypeError, OverflowError):
        return store.Capture(req, stamp, "", 0, "invalid_quarterly_page")


def load(*, persist=False, pilot=False, limit=None):
    if limit is not None and (type(limit) is not int or not 1 <= limit <= 276):
        raise ValueError("unexpected quarterly page count")
    listings = universe()
    names, index, _, codes, _ = prior._master(None, False)
    orgs = {s: portal.issuer(codes, s) for s in listings}
    if any(v is None for v in orgs.values()):
        raise ValueError("quarterly company missing from approved catalogue")
    population, records, budget = prior._stored(DATA)
    if names != population:
        raise ValueError("issuer population changed")
    linked, todo, proof = review(orgs, index, records)
    if pilot:
        todo = [q for q in todo if q.params["symbol"] in PILOT]
    if not persist or not todo:
        return linked, proof
    attempts = retry_counts(records)
    todo = [q for q in todo if attempts[q.key] < MAX_ATTEMPTS]
    if not todo:
        return linked, proof
    pending, counts = archive._Buffer(), Counter()
    try:
        with httpx.Client() as client:
            for group in batched(todo[:limit], 8, strict=False):
                with receipt_group(pending, names) as batch:
                    for q in group:
                        if budget[0] < 1 or budget[1] < portal.LIMIT:
                            raise ValueError("quarterly catalogue budget exhausted")
                        cap = _acquire(client, q)
                        batch.append(numbered(cap, attempts[q.key]))
                        budget[0] -= 1
                        budget[1] -= cap.packet()["bytes"]
                        counts[cap.error or "ok"] += 1
                        if cap.error and cap.error != "transport_error":
                            raise RuntimeError("quarterly directory stopped: " + cap.error)
                        if counts["transport_error"] >= 3:
                            break
                        sleep(.85)
                if counts["transport_error"] >= 3:
                    print("paused for transport errors", flush=True)
                    break
    finally:
        pending.flush(wait=True)
    return load()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect", action="store_true")
    parser.add_argument("--pilot", action="store_true")
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    _, evidence = load(persist=args.collect, pilot=args.pilot, limit=args.limit)
    print(json.dumps(evidence, ensure_ascii=False))
