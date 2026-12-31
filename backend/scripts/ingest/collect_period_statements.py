"""Capture historical statement pages as raw evidence only. Default is a read-only audit."""

import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from itertools import product

from sqlalchemy.orm import Session

from app.data_sources import eastmoney_period_statements as source
from app.utils.duckdb_write_lock import duckdb_write_lock
from scripts.ingest import annual_evidence as store

DATASET = store.HISTORICAL_TABLES


def request(key):
    report, period, scope, page = key
    return store.Request(
        "eastmoney", report, source.params(report, period, scope, page), DATASET,
    )


def capture(key):
    req = request(key)
    try:
        raw = source.fetch(*key)
    except Exception:
        return store.Capture(req, datetime.now(UTC), "", 0, "transport_error")
    observed = datetime.now(UTC)
    try:
        _, rows = source.parse(raw, *key)
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return store.Capture(req, observed, raw, 0, "invalid_response")
    return store.Capture(req, observed, raw, len(rows))


def inventory():
    valid = {}
    with store.control() as conn, Session(bind=conn) as db:
        for batch, item in store._captures(db, dataset=DATASET):
            if item.error:
                continue
            if item.request.key in valid:
                raise ValueError("conflicting statement versions require review")
            valid[item.request.key] = (batch, item)
    return valid


def save(captures):
    with duckdb_write_lock(store.path().parent / "duckdb_write.lock", timeout_seconds=60):
        with store.control(write=True) as conn, Session(bind=conn, autoflush=False) as db:
            with db.begin():
                ids = store._append(db, captures)
                if not ids:
                    return []
                return list(store._captures(db, ids, dataset=DATASET))


def gather(keys, existing, pool):
    todo = [key for key in keys if request(key).key not in existing]
    if pool and todo:
        new = list(pool.map(capture, todo))
        # Identical failed attempts reuse an existing receipt and have no new ID.
        for batch, item in save(new):
            if not item.error:
                existing[item.request.key] = (batch, item)
        for item in new:
            if item.error:
                print("failed", item.request.key, item.error, flush=True)
            elif item.request.key not in existing:
                raise ValueError("concurrent capture, re-audit before retrying")
    result = {}
    for key in keys:
        record = existing.get(request(key).key)
        if record:
            batch, item = record
            if item.request != request(key):
                raise ValueError(f"unexpected receipt {batch}")
            result[key] = source.parse(item.raw, *key)
    return result


def audit_period(period, scope, existing, pool):
    first = [(report, period, scope, 1) for report in source.tables.REPORTS]
    parts = gather(first, existing, pool)
    rest = []
    size = source.tables.PAGE_SIZE
    for key, (count, _) in parts.items():
        rest.extend((*key[:3], n) for n in range(2, (count + size - 1) // size + 1))
    for start in range(0, len(rest), store.MAX_GROUP):
        parts.update(gather(rest[start:start + store.MAX_GROUP], existing, pool))
    complete = {}
    issuers = {}
    for key in first:
        if key not in parts:
            continue
        pages = (parts[key][0] + size - 1) // size
        keys = [(*key[:3], n) for n in range(1, pages + 1)]
        if all(k in parts for k in keys):
            complete[key[0]] = source.complete([parts[k] for k in keys])
            issuers[key[0]] = {
                row["SECUCODE"]: row["ORG_CODE"] for k in keys for row in parts[k][1]
            }
    shared = set.intersection(*complete.values()) if len(complete) == 3 else None
    same_issuer = None
    if shared is not None:
        same_issuer = sum(
            isinstance(code := issuers["INCOME"][symbol], str) and code.isdigit()
            and all(index[symbol] == code for index in issuers.values())
            for symbol in shared
        )
    return dict(
        period=period, scope=scope, pages=len(parts), rows=sum(len(r) for _, r in parts.values()),
        tables={k: len(v) for k, v in complete.items()},
        all_three=len(shared) if shared is not None else None, same_issuer=same_issuer,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect", action="store_true")
    args = parser.parse_args()
    existing = inventory()
    allowed = {
        request((report, period, scope, page)).key
        for (period, scope), report, page in product(
            source.PERIODS, source.tables.REPORTS, range(1, 13),
        )
    }
    if not existing.keys() <= allowed:
        raise ValueError("foreign receipts in historical statement dataset")
    results = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        for period, scope in source.PERIODS:
            result = audit_period(period, scope, existing, pool if args.collect else None)
            print(json.dumps(result), flush=True)
            results.append(result)
    if sum(r["pages"] for r in results) != len(existing):
        raise ValueError("unreconciled page outside reported totals")
    print(json.dumps(dict(
        verified_pages=len(existing), rows=sum(r["rows"] for r in results),
        raw_only=True, pit_verified=False,
    )))
    return int(any(r["all_three"] is None for r in results))


if __name__ == "__main__":
    raise SystemExit(main())
