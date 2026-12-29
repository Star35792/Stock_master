"""Capture missing historical annual statements, with a resumable raw-only request plan."""

import argparse
import json
from collections import deque
from dataclasses import replace
from datetime import UTC, datetime
from itertools import batched
from time import sleep

from sqlalchemy.exc import OperationalError

from app.data_sources import hithink_statement_batch as hi
from app.utils.duckdb_write_lock import DuckDbWriteLockTimeout
from scripts.ingest import annual_evidence as store

UNIVERSE = "526ff06fd9a478b6c25c377effdd908e60f3c5ff4eb407991031ba188fc1cafc"
START, END = 2016, 2021
YEARS = range(START, 2026)


def statement(kind, names):
    return store.Request(store.SOURCES[0], kind, hi.request_params(kind, names, START, END))


def summary(year, page):
    from app.data_sources import eastmoney_annual as em

    return store.Request(store.SOURCES[1], "annual_summary", em.request_params(year, page))


def load(dataset=store.DATASET):
    names, rows = store.read(dataset)
    if store.digest(names) != UNIVERSE:
        raise ValueError("unexpected historical main-board population")
    done = {}
    for i, c in rows.items():
        if not c.error:
            if c.request.key in done:
                raise ValueError("multiple versions require review")
            done[c.request.key] = (i, c)
    return names, done


def _fetch(request, get, parse):
    for attempt in range(3):
        try:
            raw = get()
        except hi.BatchError as e:
            reason = e.reason
        except (OSError, RuntimeError, ValueError):
            reason = "source_error"
        else:
            stamp = datetime.now(UTC)
            try:
                n = parse(raw)
            except (TypeError, KeyError, ValueError, RuntimeError):
                # Keep only data-bearing protocol errors, never an HTTP error page/header.
                try:
                    obj = json.loads(raw)
                    if not isinstance(obj, dict) or not (
                        isinstance(obj.get("data"), (dict, list))
                        or isinstance(obj.get("result"), (dict, list))
                    ):
                        raise ValueError("no data envelope")
                    capture = store.Capture(request, stamp, raw, 0, "rejected_data")
                    capture.packet()
                except (KeyError, TypeError, ValueError):
                    return store.Capture(request, stamp, "", 0, "invalid_response")
                return capture
            return store.Capture(request, stamp, raw, n)
        if reason not in ("rate_limited", "network_error", "timeout", "source_error"):
            break
        if attempt < 2:
            sleep((2, 6)[attempt])
    return store.Capture(request, datetime.now(UTC), "", 0, reason)


def _save(group, names, *, wait=True):
    # Independent readers can hold the OS file handle outside the project's writer lock.
    # Keep the captured bytes in memory. Release the lock before each bounded backoff.
    for attempt in range(361):
        try:
            saved = store.append(group, names)
            break
        except (OperationalError, DuckDbWriteLockTimeout) as exc:
            if attempt == 360 or (
                isinstance(exc, OperationalError) and not any(msg in str(exc.orig) for msg in (
                    "File is already open in", "Conflicting lock is held",
                    "另一个程序正在使用此文件",
                ))
            ):
                raise
            if not wait:
                return False
            if attempt % 12 == 0:
                print("annual store busy, retaining current batch in memory", flush=True)
            sleep(min(10, 2**attempt))
    print(json.dumps(dict(
        source=group[0].request.source, batches=saved, requests=len(group),
        rows=sum(c.count for c in group), bytes=sum(len(c.raw.encode()) for c in group),
        failed=[c.error for c in group if c.error],
    )), flush=True)
    return True


class _Buffer:
    """Allow collection during read contention. Never leave a second copy on disk."""

    def __init__(self):
        self.waiting = deque()
        self.size = 0

    def __call__(self, group, names):
        if not group or len(group) > store._batch_size(group[0].request.dataset):
            raise ValueError("invalid buffer group size")
        size = sum(x.packet()["bytes"] for x in group)
        if size > 60_000_000:
            raise ValueError("raw group exceeds capacity")
        if self.size + size > 60_000_000 or len(self.waiting) >= 80:
            self.flush(wait=True)
        self.waiting.append((tuple(group), names, size))
        self.size += size
        self.flush(wait=False)
        if self.waiting:
            print(f"pending read-lock release: {len(self.waiting)} groups, {self.size} bytes",
                  flush=True)

    def flush(self, *, wait):
        while self.waiting:
            group, names, size = self.waiting[0]
            if not _save(group, names, wait=wait):
                return
            self.waiting.popleft()
            self.size -= size
            if self.waiting:
                # Yield between committed groups so an audit reader or a second
                # collector can acquire the same non-fair Windows file lock.
                sleep(.12)


def statements(names, done, *, limit=None, save=_save):
    pending = [
        (kind, codes) for codes in batched(names, 10, strict=False) for kind in hi.PATHS
        if statement(kind, codes).key not in done
    ]
    print(f"statements: {len(pending)} pending", flush=True)
    for part in batched(pending[:limit], 15, strict=False):
        captured = []
        for kind, codes in part:
            args = kind, codes, START, END
            c = _fetch(
                statement(kind, codes), lambda args=args: hi.fetch(*args),
                lambda raw, args=args: sum(map(len, hi.parse(raw, *args).values())),
            )
            captured.append(c)
            if c.error and c.error != "no_symbols":
                save(captured, names)
                raise RuntimeError(f"stopped at {codes[0]} {kind}: {c.error}")
            sleep(0.28)
        save(captured, names)


def summaries(names, done, *, save=_save):
    from app.data_sources import eastmoney_annual as em

    for year in YEARS:
        pages, actual, fresh = [], 1, []
        total, last = None, ""
        while len(pages) < actual:
            page = len(pages)+1
            q = summary(year, page)
            if q.key in done:
                _, c = done[q.key]
            else:
                args = year, page
                c = _fetch(
                    q, lambda args=args: em.fetch(*args),
                    lambda raw, args=args: len(em.parse(raw, *args)[2]),
                )
                fresh.append(c)
                sleep(0.4)
            if c.error:
                save(fresh, names)
                raise RuntimeError(f"year {year} page {page} failed: {c.error}")
            n, count, rows = em.parse(c.raw, year, page)
            if (
                not 0 < n <= store.MAX_GROUP or page > 1 and (n != actual or count != total)
                or len(rows) != c.count or not rows or rows[0]["SECUCODE"] <= last
            ):
                if fresh:
                    fresh[-1] = replace(fresh[-1], error="annual_page_drift")
                    save(fresh, names)
                raise ValueError("inconsistent annual page")
            total, last = count, rows[-1]["SECUCODE"]
            actual = n
            pages.append(c.raw)
        if fresh:
            save(fresh, names)
        records = em.parse_year(pages, year)
        print(f"{year}: {len(records)} checked rows in {actual} pages", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect", choices=("statements", "summaries", "both"))
    parser.add_argument("--limit", type=int, help="upper bound of new statement requests")
    args = parser.parse_args()
    if args.limit is not None and (args.collect != "statements" or args.limit < 1):
        parser.error("limit applies to a positive number of statement requests")
    names, done = load()
    print(f"securities={len(names)}, archived requests={len(done)}", flush=True)
    buffer = _Buffer()
    try:
        if args.collect in ("statements", "both"):
            statements(names, done, limit=args.limit, save=buffer)
        if args.collect in ("summaries", "both"):
            summaries(names, done, save=buffer)
    finally:
        buffer.flush(wait=True)


if __name__ == "__main__":
    main()
