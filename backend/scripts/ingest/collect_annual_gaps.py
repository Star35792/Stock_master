"""Recheck only missing recent annual versions and reports dated after receipt. Raw only."""

import argparse
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from itertools import batched
from time import sleep

import duckdb

from scripts.ingest import (
    annual_evidence as store,
    annual_financial_market as fm,
    collect_annual_evidence as collect,
)

hi = collect.hi
YEARS = range(collect.END+1, collect.YEARS[-1]+1)


def required(reports, lives):
    """Keep delisted securities through the last fiscal year that ends during listing."""
    result = {}
    for s, (start, end) in lives.items():
        for year in YEARS:
            day = date(year, 12, 31)
            if start > day or end and end <= day:
                continue
            for kind in fm.METRICS:
                key = s, year, kind
                part = reports.get(key)
                if part is None:
                    result[key] = "missing"
                elif max(part.days) > part.ref.observed_at.astimezone(fm.SH).date():
                    result[key] = "late"
    return result


def requests(scope):
    """Do not redownload good statement years. Combine identical adjacent coverage gaps."""
    groups = {}
    for s, year, kind in sorted(scope):
        groups.setdefault((kind, s), []).append(year)
    spans = {}
    for (kind, s), years in groups.items():
        first = last = years[0]
        for y in years[1:]:
            if y != last + 1:
                spans.setdefault((kind, first, last), []).append(s)
                first = y
            last = y
        spans.setdefault((kind, first, last), []).append(s)
    for (kind, a, b), symbols in sorted(spans.items()):
        for codes in batched(symbols, 10, strict=False):
            args = kind, codes, a, b
            yield store.Request(fm.HI, kind, hi.request_params(*args), store.SUPPLEMENT), args


def _scope():
    names, prior = store.read(store.SUPPLEMENT)
    if store.digest(names) != collect.UNIVERSE:
        raise ValueError("changed main-board population")
    with duckdb.connect(str(store.path()), read_only=True, config={
        "threads": 1, "memory_limit": "192MB", "max_temp_directory_size": "0B",
    }) as db:
        lives = fm._catalog(db, names)
        recent = dict(fm._recent(db, names))
    known = {}
    for i, cap in prior.items():
        if cap.error and cap.error != "no_symbols":
            continue
        if cap.request.key in known:
            raise ValueError("ambiguous gap receipt")
        known[cap.request.key] = i, cap
    return names, required(recent, lives), known


def collect_missing():
    names, scope, prior = _scope()
    pending = [(q, args) for q, args in requests(scope) if q.key not in prior]
    print("request plan", len(pending), Counter(scope.values()), flush=True)
    buffer = collect._Buffer()
    try:
        for group in batched(pending, 10, strict=False):
            fresh = []
            for q, args in group:
                c = collect._fetch(
                    q, lambda args=args: hi.fetch(*args),
                    lambda raw, args=args: sum(map(len, hi.parse(raw, *args).values())),
                )
                fresh.append(c)
                if c.error and c.error != "no_symbols":
                    buffer(fresh, names)
                    raise RuntimeError(f"stopped at {q.kind}: {c.error}")
                sleep(0.35)
            buffer(fresh, names)
    finally:
        buffer.flush(wait=True)


def read_supplement():
    """Keep the original revision ledger intact. Return only separately attested new parts."""
    _, scope, known = _scope()
    supplement = {}
    for q, args in requests(scope):
        i, cap = known.pop(q.key)
        if cap.request != q:
            raise ValueError("unmatched gap request")
        if cap.error == "no_symbols":
            continue
        decoded = hi.parse(cap.raw, *args)
        if cap.count != sum(map(len, decoded.values())):
            raise ValueError("supplemental raw count mismatch")
        for s, rows in decoded.items():
            kind = q.kind
            ref = fm.Reference(
                fm.HI, kind, i, sha256(cap.raw.encode()).hexdigest(), cap.observed.astimezone(UTC),
            )
            for row in rows:
                key = (s, row["fiscal_year"], kind)
                if key not in scope or key in supplement:
                    raise ValueError("unrequested or duplicate supplemental year")
                stamp = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(
                    milliseconds=row["report_date_ms"],
                )
                day = stamp.astimezone(fm.SH).date()
                if day <= date(key[1], 12, 31) or day > ref.observed_at.astimezone(fm.SH).date():
                    continue
                supplement[key] = fm._Part(ref, (day,), tuple(
                    row.get(k) for k in fm.METRICS[kind]
                ))
    if known:
        raise ValueError("unexpected supplemental batches")
    return supplement


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--collect", action="store_true")
    if cli.parse_args().collect:
        collect_missing()
    parts = read_supplement()
    print(len(parts), "dated gap reports", Counter(k[2] for k in parts))
