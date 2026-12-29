"""Audit missing annual F10 evidence offline. --collect adds only unresolved raw receipts."""

import argparse
import json
from collections import Counter, defaultdict
from datetime import date
from itertools import batched
from time import sleep
from typing import NamedTuple

import duckdb
from sqlalchemy.exc import OperationalError

from app.data_sources import eastmoney_missing as f10
from scripts.ingest import (
    annual_evidence as store,
    annual_financial_market as market,
    collect_annual_evidence as annual,
)

EXTRA = {("002717.SZ", y) for y in range(2022, 2026)}
EXPECTED_GAPS, EXPECTED_NAMES = 1297, 3370
_, _, MAX_REQUESTS, MAX_BYTES = store._rules(store.MISSING)


class Scope(NamedTuple):
    names: tuple
    targets: tuple
    issuers: dict


class Job(NamedTuple):
    kind: str
    symbol: str
    years: tuple
    company_type: int

    def request(self):
        params = f10.request_params(
            self.kind, self.symbol, self.years, company_type=self.company_type,
        )
        return store.Request("eastmoney", self.kind, params, store.MISSING)

    def parse(self, raw):
        return f10.parse(raw, self.kind, self.symbol, self.years, company_type=self.company_type)

    def fetch(self):
        try:
            return f10.fetch(self.kind, self.symbol, self.years, company_type=self.company_type)
        except (OSError, RuntimeError, ValueError) as exc:
            # Do not have the shared retry loop turn one planned request into
            # several HTTP calls. Never persist URLs, header values or response text as errors.
            code = getattr(exc.__cause__ or exc, "code", None)
            reason = f"f10_http_{code}" if type(code) is int else "f10_transport"
            raise annual.hi.BatchError(reason) from exc


class Review(NamedTuple):
    rows: dict
    pending: tuple
    summary: dict


def _scope(lives, summaries):
    eligible = set()
    for symbol, (start, end) in lives.items():
        for year in annual.YEARS:
            day = date(year, 12, 31)
            if start <= day and (end is None or end > day):
                eligible.add((symbol, year))
    gaps = eligible.difference(summaries)
    if (
        len(lives) != EXPECTED_NAMES or len(gaps) != EXPECTED_GAPS or not EXTRA <= eligible
        or {y for _, y in summaries} != set(annual.YEARS)
    ):
        raise ValueError("unexpected annual summary coverage or historical listing periods")
    issuers = {k: summaries[k].org for k in EXTRA.intersection(summaries)}
    return Scope(tuple(lives), tuple(sorted(gaps | EXTRA)), issuers)


def scope():
    """Freeze the same historical symbol list and original, authenticated CPD observations."""
    names, done = annual.load()
    with duckdb.connect(str(store.path()), read_only=True, config={
        "threads": 1, "memory_limit": "192MB", "max_temp_directory_size": "0B",
    }) as db:
        lives = market._catalog(db, names)
    summaries = market._summaries(names, done, set())
    return _scope(lives, summaries)


def _read(action):
    # Large groups of issuer PDFs can keep another process writing for over
    # a minute. Retry only file contention, never a data or parser error.
    for i in range(91):
        try:
            return action()
        except (OperationalError, duckdb.IOException) as exc:
            if i == 90 or not any(v in str(exc) for v in (
                "Cannot open file", "File is already open", "Conflicting lock is held",
                "另一个程序正在使用此文件",
            )):
                raise
            sleep(2)


def _jobs(layouts, kinds):
    groups = defaultdict(list)
    for (symbol, year), layout in layouts.items():
        groups[symbol, layout].append(year)
    for (symbol, layout), years in sorted(groups.items()):
        for part in batched(sorted(years, reverse=True), f10.MAX_YEARS, strict=False):
            for kind in kinds:
                yield Job(kind, symbol, part, layout)


def review(plan, captures):
    """Authenticate every prior request and rebuild the routing from the annual income rows."""
    done, errors, size = {}, Counter(), 0
    hashes, archived, batches = [], set(), set()
    for batch, cap in captures.items():
        packet = cap.packet()
        key = cap.request.key
        size += packet["bytes"]
        hashes.append((batch, key, packet["response_sha256"], cap.observed, cap.error))
        archived.add(key)
        if cap.error:
            errors[cap.error] += 1
        elif key in done:
            raise ValueError("multiple successful F10 versions require review")
        else:
            done[key] = batch, cap
    if size > MAX_BYTES or len(captures) > MAX_REQUESTS:
        raise ValueError("excessive F10 archive")
    rows, orgs, requests = {}, dict(plan.issuers), set()
    missing, empty, layouts = Counter(), set(), {}
    pending = ([], [], [])

    def check(jobs, stage):
        for job in jobs:
            req = job.request()
            if req.key in requests:
                raise ValueError("duplicate planned annual request")
            requests.add(req.key)
            record = market._receipt(req, done, batches)
            if record is None:
                pending[stage].append(job)
                continue
            cap, ref = record
            received = job.parse(cap.raw)
            if cap.count != len(received):
                raise ValueError("F10 row count drift")
            unreported = set(job.years)
            for row in received:
                year = int(row["REPORT_DATE"][:4])
                unreported.remove(year)
                key = job.symbol, year
                full = *key, job.kind
                if full in rows or orgs.setdefault(key, row["ORG_CODE"]) != row["ORG_CODE"]:
                    raise ValueError("inconsistent F10 issuer or overlapping receipts")
                rows[full] = ref, row
                if job.kind == "income":
                    layouts[key] = f10.COMPANY_TYPES[row["ORG_TYPE"]]
            missing[job.kind] += len(unreported)
            if job.kind == "income":
                empty.update((job.symbol, year) for year in unreported)

    check(_jobs(dict.fromkeys(plan.targets, 4), ("income",)), 0)
    # No second-stage requests until the complete income set has frozen the grouping.
    if not pending[0]:
        check(_jobs(layouts, ("cash_flow", "balance")), 1)
        # Only residual years can use a generic layout without a same-year classification.
        check(_jobs(dict.fromkeys(empty, 4), ("cash_flow", "balance")), 2)
    if done or not archived <= requests:
        raise ValueError("unplanned or prematurely routed F10 receipt")
    complete = {(s, y) for s, y in plan.targets if all((s, y, k) in rows for k in f10.KINDS)}
    unresolved = sorted(set(plan.targets)-complete)
    summary = dict(
        version=f10.VERSION, dataset=store.MISSING, raw_only=True, pit_verified=False,
        symbols=len({s for s, _ in plan.targets}), targets=len(plan.targets),
        targets_sha256=store.digest(plan.targets), requests_sha256=store.digest(sorted(requests)),
        batches=len(captures), bytes=size, errors=errors,
        receipts_sha256=store.digest(sorted(hashes)),
        pending_income=len(pending[0]), pending_routed=len(pending[1]),
        pending_unclassified=len(pending[2]), income_missing=len(empty),
        all_requests_archived=not any(pending), unreported=missing, received=len(rows),
        by_kind=Counter(k for _, _, k in rows), three_statements=len(complete),
        unresolved=len(unresolved), unresolved_by_year=Counter(y for _, y in unresolved),
        unresolved_sha256=store.digest(unresolved),
        observations_sha256=store.digest(sorted(rows.items())),
        updates_missing=sum(r["UPDATE_DATE"] is None for _, r in rows.values()),
        later_updates=sum(
            r["UPDATE_DATE"] is not None and r["UPDATE_DATE"] > r["NOTICE_DATE"]
            for _, r in rows.values()
        ),
    )
    return Review(rows, pending, summary)


def _offline(plan):
    names, records = _read(lambda: store.read(store.MISSING))
    if names != plan.names:
        raise ValueError("changed annual F10 universe")
    return review(plan, records)


def load():
    """Return {(symbol, year, kind): (market.Reference, raw projection)} and the audit summary."""
    result = _offline(_read(scope))
    return result.rows, result.summary


def _capture(plan, jobs, summary, limit):
    buffer = annual._Buffer()
    group = []
    size, count = summary["bytes"], 0
    try:
        for job in jobs:
            if (
                count >= limit or summary["batches"]+count >= MAX_REQUESTS
                or size+f10.MAX_BYTES > MAX_BYTES
            ):
                break
            cap = annual._fetch(job.request(), job.fetch, lambda raw, j=job: len(j.parse(raw)))
            group.append(cap)
            count += 1
            size += len(cap.raw.encode("utf-8"))
            if cap.error:
                raise RuntimeError(f"F10 stopped: {job.symbol} {job.kind} {job.years} {cap.error}")
            if len(group) == store.MAX_GROUP:
                buffer(group, plan.names)
                group = []
            sleep(0.6)
    finally:
        try:
            if group:
                buffer(group, plan.names)
        finally:
            buffer.flush(wait=True)
    return count


def run(*, collect=False, limit=None):
    if type(collect) is not bool or limit is not None and (
        not collect or type(limit) is not int or not 0 < limit <= MAX_REQUESTS
    ):
        raise ValueError("a positive bounded request limit is only valid with --collect")
    plan = _read(scope)
    result = _offline(plan)
    budget = MAX_REQUESTS if limit is None else limit
    sent = 0
    if collect:
        for stage in range(3):
            jobs = result.pending[stage]
            if not jobs:
                continue
            print(f"F10 stage {stage+1}, pending {len(jobs)}, remaining {budget-sent}", flush=True)
            sent += _capture(plan, jobs, result.summary, budget-sent)
            result = _offline(plan)
            if result.pending[stage] or sent >= budget:
                break
    return dict(result.summary, new_requests=sent)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect", action="store_true", help="otherwise audit locally")
    parser.add_argument("--limit", type=int, help="maximum new requests this run")
    print(json.dumps(run(**vars(parser.parse_args())), ensure_ascii=False, sort_keys=True))
