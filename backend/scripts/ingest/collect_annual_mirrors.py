"""Find contemporary copies of requested issuer PDFs without scanning every company."""

import argparse
from collections import Counter
from itertools import batched
from time import sleep

from sqlalchemy.exc import OperationalError

from app.data_sources import annual_mirrors as vendor
from scripts.ingest import annual_evidence as store, collect_annual_evidence as archive
from scripts.research import annual_stock_scope as scope, bank_stock_scope as banks

# The FY2023 bank cohort and the vendor disagreement cohort
# share one issuer-year. Bind the original eight-code request instead of
# fetching the same issuer in a different group or double-counting its mirror.
SHARED_QUERY = 2023, (
    "600560.SH", "600578.SH", "600605.SH", "600692.SH",
    "600725.SH", "600791.SH", "600926.SH", "601212.SH",
)
SHARED_KEY = "c9c8cfc68805cde4ab1a0c1d943934721f415f347172b1a9f4cc7e0b2495b305"


def plans(targets):
    if store.digest(sorted(targets)) == banks.KEYS:
        if request(SHARED_QUERY, 1).key != SHARED_KEY:
            raise ValueError("changed shared issuer group")
        yield SHARED_QUERY
        targets = set(targets) - {(s, SHARED_QUERY[0]) for s in SHARED_QUERY[1]}
    for year in archive.YEARS:
        names = sorted(s for s, y in targets if year == y)
        for group in batched(names, 8, strict=False):
            yield year, group


def request(args, page):
    return store.Request(
        "eastmoney", "issuer_directory", vendor.params(*args, page), store.MIRROR,
    )


def targets_for(scope_sha256, *, missing=False, conflicts=False):
    primary = scope.read(scope_sha256)
    if not missing and not conflicts:
        return primary
    if missing and conflicts:
        raise ValueError("one disjoint issuer cohort at a time")
    # Keep the originally requested pages byte-for-byte stable when adding a
    # separate audit for missing companies. None of this changes the trade list.
    from scripts.ingest import collect_annual_missing as gaps
    incomplete = set(gaps._read(gaps.scope).targets)
    if not conflicts:
        return tuple(sorted(incomplete.difference(primary)))
    from scripts.ingest import collect_baostock_annual as bao
    # All three cohorts use the same receipt-verified population as the
    # independent cross-check. Never rank or filter by strategy performance.
    _, keys, _ = gaps._read(lambda: bao.plan(scope_sha256))
    return tuple(sorted(set(keys).difference(primary, incomplete)))


def target_options(parser):
    parser.add_argument("scope_sha256")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--missing", action="store_true", help="audit missing summaries")
    group.add_argument("--conflicts", action="store_true", help="audit vendor disagreements")
    group.add_argument("--banks", action="store_true", help="verify the separate bank cohort")
    parser.add_argument("--collect", action="store_true")


def selected(options):
    if options.banks:
        return banks.read(options.scope_sha256)
    if options.conflicts or options.missing:
        # Multi-source cohort construction opens several independent readers.
        # Hold the project mutex only for the local snapshot, never during HTTP.
        lock = store.path().parent / "duckdb_write.lock"
        with store.duckdb_write_lock(lock, timeout_seconds=1200, poll_interval_seconds=.05):
            return targets_for(
                options.scope_sha256, missing=options.missing, conflicts=options.conflicts,
            )
    return targets_for(options.scope_sha256)


def _disjoint(requests, targets):
    """Other cohorts may share this archive, never an overlapping signed query."""
    from app.data_sources.eastmoney import normalize_symbol
    wanted = set(targets)
    for _, c in requests.values():
        fields = c.request.params
        year = int(fields["begin_time"][:4])-1
        group = tuple(normalize_symbol(code) for code in fields["stock_list"].split(","))
        if (
            request((year, group), fields["page_index"]) != c.request
            or any((symbol, year) in wanted for symbol in group)
        ):
            raise ValueError("unknown filing index receipts")


def _prior():
    for retry in range(21):
        try:
            return archive.load(store.MIRROR)
        except OperationalError as exc:
            if retry == 20 or "Cannot open file" not in str(exc.orig):
                raise
            sleep(2)


def _group(args, prior, names, save, *, collect):
    records, captures, ids = [], [], []
    top = 1
    try:
        while len(records) < top:
            page = len(records) + 1
            q = request(args, page)
            if q.key in prior:
                batch, c = prior.pop(q.key)
                if c.request != q or c.error:
                    raise ValueError("invalid stored filing index page")
                ids.append(batch)
            elif collect:
                fields = *args, page
                c = archive._fetch(
                    q, lambda fields=fields: vendor.fetch(*fields),
                    lambda payload, fields=fields: vendor.parse(payload, *fields)[2],
                )
                captures.append(c)
                sleep(.68)
                if c.error:
                    raise RuntimeError(f"filing index {args[0]} {args[1][0]} {page}: {c.error}")
            else:
                raise ValueError(f"missing filing index {args} page {page}")
            n, _, size = vendor.parse(c.raw, *args, page)
            if size != c.count or page > 1 and n != top:
                raise ValueError("unstable annual mirror request")
            top = n
            records.append(c.raw)
        rows = vendor.complete(records, *args)
    finally:
        if captures:
            save(captures, names)
    return rows, ids


def _read(targets, *, collect):
    names, prior = _prior()
    if len(set(targets)) != len(targets) or not {s for s, _ in targets} <= set(names):
        raise ValueError("out-of-scope filing symbol")
    groups = tuple(plans(targets))
    allowed = {request(args, page).key for args in groups for page in range(1, 11)}
    _disjoint({k: v for k, v in prior.items() if k not in allowed}, targets)
    print("mirror index", len(targets), "stock-years", len(groups), "groups", flush=True)
    wanted = set(targets)
    result, pending, buffer, stats = {}, [], archive._Buffer(), Counter()

    def save(captures, names):
        if len(pending) + len(captures) > store.MAX_GROUP:
            buffer(pending, names)
            pending.clear()
        pending.extend(captures)

    try:
        for args in groups:
            shared = args == SHARED_QUERY and store.digest(sorted(wanted)) == banks.KEYS
            rows, ids = _group(args, prior, names, save, collect=collect and not shared)
            for page, filing in rows:
                if (filing.symbol, filing.year) not in wanted:
                    if not shared:
                        raise ValueError("unexpected issuer returned from filing group")
                    continue
                stats[filing.status] += 1
                if not collect:
                    key = filing.symbol, filing.year
                    result.setdefault(key, []).append((filing, ids[page - 1]))
        _disjoint(prior, targets)
    finally:
        if pending:
            buffer(pending, names)
        buffer.flush(wait=True)
    print("filings", dict(stats), flush=True)
    return result


def lookup(targets):
    return _read(targets, collect=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    target_options(parser)
    opt = parser.parse_args()
    _read(selected(opt), collect=opt.collect)
