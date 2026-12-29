"""Preserve exactly one original filing per matched issuer and fiscal year in raw."""

import argparse
import base64
from collections import Counter
from datetime import UTC, datetime
from time import sleep

from sqlalchemy.exc import OperationalError

from app.data_sources import issuer_filing as source
from scripts.ingest import (
    annual_evidence as store,
    annual_issuer as issuer,
    collect_annual_evidence as annual,
    collect_annual_mirrors as copies,
)

MAX_BODY = 10_666_668


def _fetch(q, budget):
    for i in range(3):
        if budget["attempts"] < 1 or budget["space"] < MAX_BODY:
            raise ValueError("issuer request or remaining storage budget exhausted")
        budget["attempts"] -= 1
        try:
            raw = source.fetch(q.source, q.params["url"])
        except source.FilingError as exc:
            reason = exc.reason
            if exc.status is not None:
                print(f"issuer {q.source} HTTP {exc.status}", flush=True)
            if reason != "transport_error" or i == 2 or not budget["attempts"]:
                return store.Capture(q, datetime.now(UTC), "", 0, reason)
            sleep(2 ** (i+1))
        else:
            data = base64.b64encode(raw).decode("ascii")
            budget["space"] -= len(data)
            return store.Capture(q, datetime.now(UTC), data, 1)
    raise AssertionError("unreachable retry state")


def plan(keys):
    for retry in range(10):
        try:
            index, proof = issuer.catalog(keys)
            meta = issuer.existing(index)
            return index, proof, meta
        except OperationalError as exc:
            if retry == 9 or "Cannot open file" not in str(exc.orig):
                raise
            sleep(2)


def collect(keys, *, persist=False, limit=None, only_source=None):
    if only_source is not None and only_source not in source.HOSTS:
        raise ValueError("unknown attachment provider")
    lock = store.path().parent / "duckdb_write.lock"
    with store.duckdb_write_lock(lock, timeout_seconds=1200, poll_interval_seconds=.05):
        directory, proof, (names, (used, size), good, errors) = plan(keys)
    todo = [v for k, v in directory.items() if v.files and k not in good]
    if only_source:
        todo = [v for v in todo if any(q.source == only_source for q in v.files)]
    # Resolve the cross-listed copies together. Preserve the order of all older cohorts.
    todo.sort(key=lambda event: (
        not event.files[0].params.get("audit_only_copy"),
        event.files[0].source in ("cs", "stcn"),
    ))
    print("issuer procurement", proof, "already stored", len(good), "prior errors", errors,
          "remaining", len(todo), flush=True)
    if not persist:
        return
    if limit is not None and (type(limit) is not int or limit < 1):
        raise ValueError("positive filing limit required")
    _, _, batch_limit, byte_limit = store._rules(store.DOCUMENTS)
    budget = dict(attempts=batch_limit-used, space=byte_limit-size)
    pending, buffer, counts = [], annual._Buffer(), Counter()
    stopped = {}
    try:
        for entry in todo[:limit]:
            files = [q for q in entry.files if only_source is None or q.source == only_source]
            if files[0].source in stopped:
                counts["source_stopped"] += 1
                continue
            for q in files:
                if q.source in stopped:
                    break
                cap = _fetch(q, budget)
                pending.append(cap)
                counts[cap.error or cap.request.source] += 1
                if len(pending) == store.PDF_GROUP:
                    buffer(pending, names)
                    pending.clear()
                if cap.error in ("rate_limited", "http_error"):
                    # For a reviewed audit copy, stop that source at the first
                    # refusal. Do not retry its file or switch URLs. Other
                    # independent providers can still serve unrelated issuers.
                    if q.params.get("audit_only_copy"):
                        stopped[q.source] = cap.error
                        break
                    raise RuntimeError(f"issuer collection stopped: {q.source} {cap.error}")
                sleep(0.6)
                if cap.error is None:
                    break
            if cap.error:
                counts["unresolved"] += 1
            if sum(counts.values()) % 25 == 0:
                print("receipts", dict(counts), flush=True)
    finally:
        try:
            if pending:
                buffer(pending, names)
        finally:
            buffer.flush(wait=True)
    print("capture", dict(counts), flush=True)
    if stopped:
        raise RuntimeError(f"issuer sources stopped: {stopped}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    copies.target_options(parser)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--only-source", choices=tuple(source.HOSTS),
                        help="Use only this already-linked provider for unresolved attachments")
    args = parser.parse_args()
    targets = copies.selected(args)
    collect(targets, persist=args.collect, limit=args.limit, only_source=args.only_source)
