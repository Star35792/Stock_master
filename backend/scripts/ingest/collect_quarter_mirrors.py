"""Re-use annual search pages which already include Q1/Q3. Fetch missing issuer-years only."""

import argparse
import json
from collections import defaultdict
from datetime import UTC, datetime
from http.client import HTTPException
from itertools import batched
from time import sleep
from urllib.error import HTTPError

from app.data_sources import (
    annual_mirrors as mirror,
    eastmoney,
    quarter_filing as quarter,
)
from scripts.ingest import (
    annual_evidence as store,
    collect_annual_evidence as archive,
    collect_annual_mirrors as annual,
    collect_quarter_directories as first,
)

KIND = store.QUARTER_MIRRORS
LIMIT = 2_000_000


def request(args, page):
    return store.Request(
        "eastmoney", "issuer_quarter_directory", mirror.params(*args, page), KIND,
    )


def _acquire(args, page):
    """One transport attempt per receipt. Never retry a refusal as a generic outage."""
    req = request(args, page)
    try:
        _, raw = eastmoney.EastmoneyDataSource(retries=0)._get_json_with_raw(
            mirror.HOST, mirror.PATH, req.params, max_bytes=LIMIT,
        )
    except eastmoney.EastmoneyDataError as exc:
        cause = exc.__cause__
        if isinstance(cause, HTTPError):
            error = f"http_{cause.code}"
        elif isinstance(cause, (OSError, HTTPException)):
            error = "transport_error"
        else:
            error = "invalid_response"
        return store.Capture(req, datetime.now(UTC), "", 0, error)
    except ValueError:
        return store.Capture(req, datetime.now(UTC), "", 0, "invalid_response")
    stamp = datetime.now(UTC)
    try:
        count = mirror.parse(raw, *args, page)[2]
    except (KeyError, TypeError, ValueError, RuntimeError):
        data = json.loads(raw).get("data")
        if isinstance(data, (dict, list)):
            return store.Capture(req, stamp, raw, 0, "rejected_data")
        return store.Capture(req, stamp, "", 0, "invalid_response")
    return store.Capture(req, stamp, raw, count)


def _bind(records, dataset, keys):
    groups = defaultdict(dict)
    for batch, cap in records.items():
        q = cap.request
        label = int(q.params["begin_time"][:4])-1
        symbols = tuple(eastmoney.normalize_symbol(s) for s in q.params["stock_list"].split(","))
        page = q.params["page_index"]
        args = (label, symbols)
        plan = annual.request if dataset == store.MIRROR else request
        if q != plan(args, page):
            raise ValueError("foreign filing directory")
        if cap.error:
            continue
        overlap = {(s, label) for s in symbols} & keys
        if not overlap and dataset == store.MIRROR:
            continue
        if dataset == KIND and len(overlap) != len(symbols):
            raise ValueError("quarterly search out of scope")
        if page in groups[args]:
            raise ValueError("duplicate mirror version")
        groups[args][page] = (batch, cap)
    return groups


def _prior(records, wanted):
    result = {}
    for (label, symbols), pages in _bind(records, store.MIRROR, wanted).items():
        for symbol in symbols:
            if (symbol, label) in wanted:
                if (symbol, label) in result:
                    raise ValueError("overlapping earlier mirror lookups")
                result[symbol, label] = ((label, symbols), pages)
    return result


def _new(wanted, reuse):
    years = defaultdict(list)
    for symbol, label in sorted(wanted - reuse.keys()):
        years[label].append(symbol)
    return tuple(
        (y, names) for y, names in sorted(years.items())
        for names in batched(years[y], 10, strict=False)
    )


def _read(args, pages):
    if set(pages) != set(range(1, len(pages)+1)):
        raise ValueError("unverified quarterly mirror page sequence")
    total = 1
    raw = []
    for i in sorted(pages):
        _, cap = pages[i]
        n, _, size = mirror.parse(cap.raw, *args, i)
        if size != cap.count or i > 1 and total != n:
            raise ValueError("drifting quarterly mirror count")
        total = n
        raw.append(cap.raw)
    if total != len(raw):
        return total, {}
    mirror.complete(raw, *args)
    out = defaultdict(list)
    for i, source in enumerate(raw, 1):
        for key, copy in quarter.copies(source, args, i, pages[i][0]):
            out[key].append(copy)
    return total, out


def inspect(keys, history, extra):
    wanted = {(s, y-1) for s, y, _ in keys}
    reuse = _prior(history, wanted)
    groups = _new(wanted, reuse)
    added = _bind(extra, KIND, wanted)
    if not added.keys() <= set(groups):
        raise ValueError("unapproved or redundant quarterly mirror query")
    reused = {args: pages for args, pages in reuse.values()}
    forecasts = defaultdict(list)
    pending, identities, complete = [], [], 0
    for args in (*reused, *groups):
        pages = reused[args] if args in reused else added.get(args, {})
        top, articles = _read(args, pages)
        if len(pages) != top:
            if args in reused:
                raise ValueError("missing previously verified annual pages")
            pending.append((args, len(pages)+1))
            continue
        identities.extend(
            (batch, cap.request.key, cap.packet()["response_sha256"])
            for batch, cap in pages.values()
        )
        complete += 1
        for key, copies in articles.items():
            if key in keys:
                # A correction for the prior quarter can also appear in
                # the following year's separately dated catalogue.
                known = {c.item.article for c in forecasts[key]}
                if known.intersection(c.item.article for c in copies):
                    raise ValueError("repeated announcement for a quarterly key")
                forecasts[key].extend(copies)
    proof = dict(
        plan=first.PLAN, research_only=True, diagnostic_only=True, pit_verified=False,
        expected=len(wanted), reused_company_years=len(reuse), prior_groups=len(reused),
        new_groups=len(groups), complete_groups=complete, pages=len(identities),
        missing_groups=len(pending), observations=sum(map(len, forecasts.values())),
        failures={i: c.error for i, c in extra.items() if c.error},
        receipts_sha256=store.digest(sorted(identities)),
    )
    return dict(forecasts), pending, proof


def load(*, persist=False):
    names, history, _ = first.prior._stored(store.MIRROR)
    fresh, extra, budget = first.prior._stored(KIND)
    if names != fresh:
        raise ValueError("changed issuer scope")
    keys = set(first.targets(first.universe()))
    observations, pending, summary = inspect(keys, history, extra)
    if not persist or not pending:
        return observations, summary
    attempts = first.retry_counts(extra)
    pending = [
        (args, page) for args, page in pending
        if attempts[request(args, page).key] < first.MAX_ATTEMPTS
    ]
    if not pending:
        return observations, summary
    print("mirror review", summary, flush=True)
    buffer = archive._Buffer()
    try:
        for group in batched(pending, 8, strict=False):
            with first.receipt_group(buffer, names) as pool:
                for args, start in group:
                    if budget[0] < 1 or budget[1] < LIMIT:
                        raise ValueError("quarterly mirror budget exhausted")
                    cap = _acquire(args, start)
                    pool.append(first.numbered(cap, attempts[cap.request.key]))
                    budget[0] -= 1
                    budget[1] -= cap.packet()["bytes"]
                    if cap.error:
                        raise RuntimeError("quarterly mirrors paused: " + cap.error)
                    sleep(.8)
    finally:
        buffer.flush(wait=True)
    return load()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect", action="store_true")
    _, proof = load(persist=parser.parse_args().collect)
    print(json.dumps(proof, ensure_ascii=False))
