"""Fill gaps in title-based SSE searches, then find exact same-day public copies."""

import argparse
from collections import Counter
from time import sleep

from app.data_sources import annual_legacy, annual_mirrors as mirror, annual_notices as ann
from scripts.ingest import (
    annual_evidence as store,
    collect_annual_evidence as archive,
    collect_annual_mirrors as groups,
    collect_annual_missing as gaps,
)


def exchange(symbol, year, *, category=False):
    plan = ann.Plan("SH", year)
    q = store.Request(
        "sse", "summary_by_category" if category else "summary_by_issuer", dict(
            symbol=symbol, year=year, url=plan.url,
            query=ann.targeted(plan, symbol, category=category),
        ), store.ALIASES,
    )
    return (
        q, lambda: ann.fetch(plan, 1, symbol=symbol, category=category),
        lambda raw: ann.issuer_page(raw, plan, symbol, category=category),
    )


def same_day(item, batch):
    s, y, d = item.symbol, item.year, item.day
    q = store.Request(
        "eastmoney", "copy_by_exchange_day", dict(
            symbol=s, year=y, exchange_id=item.document_id, exchange_batch=batch,
            query=mirror.by_day(y, s, d),
        ), store.ALIASES,
    )
    return q, lambda: mirror.fetch_day(y, s, d), lambda raw: mirror.parse_day(raw, item)


def _jobs(phase, keys, official, copies):
    for key in keys:
        if not key[0].endswith(".SH"):
            continue
        listings = official.get(key, ())
        if phase < 2:
            if not listings:
                yield key, exchange(*key, category=phase == 1)
            continue
        if not listings:
            continue
        first = min(x.day for x, _ in listings)
        candidates = [(x, b) for x, b in listings if x.day == first]
        if len(candidates) != 1 or candidates[0][0].kind != "original_candidate":
            continue
        if not any(
            f.day == first and f.status == "original_candidate" for f, _ in copies.get(key, ())
        ):
            yield key, same_day(*candidates[0])


def extend(keys, official, copies, *, collect=False):
    """Supplement missing records only. Never replace a primary request or original PDF."""
    names, raw = gaps._read(lambda: store.read(store.ALIASES))
    _, _, limit, capacity = store._rules(store.ALIASES)
    space = capacity - sum(len(c.raw.encode("utf-8")) for c in raw.values())
    remaining = limit - len(raw)
    prior = {c.request.key: (i, c) for i, c in raw.items() if not c.error}
    if (
        store.digest(names) != archive.UNIVERSE
        or len(prior) != sum(c.error is None for c in raw.values())
    ):
        raise ValueError("unexpected alias directory or multiple revisions")
    targets = set(keys)
    selected = {
        k: v for k, v in prior.items()
        if (v[1].request.params["symbol"], v[1].request.params["year"]) in targets
    }
    checked, stats = [], Counter()
    reviewed = {}
    for phase, source in enumerate((official, official, copies)):
        jobs = list(_jobs(phase, keys, official, copies))
        pending, buffer = [], archive._Buffer()
        if len(jobs) > store._rules(store.ALIASES)[2]:
            raise ValueError("unexpected annual alias procurement size")
        try:
            for key, (q, fetch, parse) in jobs:
                if q.key not in selected:
                    if not collect:
                        raise ValueError(f"missing targeted filing search {key} phase {phase}")
                    if remaining < 1 or space < ann.MAX_BYTES:
                        raise ValueError("targeted search exceeds archive budget")
                    cap = archive._fetch(q, fetch, lambda raw, parse=parse: parse(raw)[0])
                    remaining -= 1
                    space -= len(cap.raw.encode())
                    pending.append(cap)
                    if len(pending) == store.MAX_GROUP:
                        buffer(pending, names)
                        pending.clear()
                    if cap.error:
                        raise RuntimeError(f"annual alias stopped at {key}: {cap.error}")
                    sleep(.75)
                    continue
                batch, cap = selected.pop(q.key)
                if cap.request != q or cap.error:
                    raise ValueError("unexpected targeted filing receipt")
                count, hits = parse(cap.raw)
                if cap.count != count:
                    raise ValueError("invalid targeted filing count")
                if phase < 2 and key in annual_legacy.REPORTS:
                    item = ann.historical_summary(
                        cap.raw, ann.Plan("SH", key[1]), key[0], category=phase == 1,
                    )
                    if item is not None:
                        prior_item, _ = reviewed.setdefault(key, (item, batch))
                        if prior_item != item:
                            raise ValueError("conflicting historical exchange listings")
                checked.append((batch, cap.packet()["response_sha256"], count))
                stats[q.kind] += 1
                stats[q.kind + "_hits"] += len(hits)
                source.setdefault(key, []).extend((item, batch) for item in hits)
        finally:
            if pending:
                buffer(pending, names)
            buffer.flush(wait=True)
        if collect and any(q.key not in prior for _, (q, _, _) in jobs):
            # Re-read committed batches to bind each copy to its official receipt.
            return False
    if selected:
        raise ValueError("unmatched alias request for this issuer")
    # These are additional readings of already bound pages. Never change which
    # searches were required in phases 0–2 or discard a conflicting notice.
    for key, (item, source_id) in reviewed.items():
        entries = official.setdefault(key, [])
        if not entries:
            entries.append((item, source_id))
        elif len(entries) == 1 and entries[0][0].document_id == item.document_id:
            if entries[0][0].kind != "uncertain" or entries[0][0].day != item.day:
                raise ValueError("unmatched secondary reading of exchange listing")
            entries[0] = item, source_id
        else:
            continue
        stats["historical_summaries"] += 1
    return dict(queries=dict(stats), pages=len(checked), digest=store.digest(checked))


def run(keys, *, collect=False):
    from scripts.ingest import annual_issuer as issuer

    lock = store.path().parent / "duckdb_write.lock"
    with store.duckdb_write_lock(lock, timeout_seconds=300):
        official, _ = gaps._read(lambda: issuer._official(set(keys)))
        copies = groups.lookup(keys)
    for _ in range(4):
        a = {k: list(v) for k, v in official.items()}
        b = {k: list(v) for k, v in copies.items()}
        proof = extend(keys, a, b, collect=collect)
        if proof is not False:
            print("targeted searches", proof, flush=True)
            print("matched", Counter(
                issuer.match(k, a.get(k, ()), b.get(k, ())).status for k in keys
            ), flush=True)
            return proof
    raise ValueError("incomplete supplementary filing index")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    groups.target_options(parser)
    opt = parser.parse_args()
    run(groups.selected(opt), collect=opt.collect)
