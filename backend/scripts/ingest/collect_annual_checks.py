"""Cross-source verification. Capture just the requested official index or statement pages."""

import argparse
from itertools import product
from time import sleep

from sqlalchemy.exc import OperationalError

from app.data_sources import eastmoney_statements as em
from scripts.ingest import annual_evidence as store, collect_annual_evidence as annual

SCOPE = tuple(product(em.REPORTS, annual.YEARS, em.EXCHANGES))


class RejectedPage(ValueError):
    """A data-bearing but unusable receipt. Independent years can still be collected."""


def statement(plan, page):
    return store.Request(
        "eastmoney", plan[0].lower(), em.request_params(*plan, page), store.CHECKS,
    )


def notice(plan, page):
    from app.data_sources import annual_notices as ann

    source = {"SH": "sse", "SZ": "szse"}[plan.venue]
    return store.Request(
        source, "annual_directory",
        dict(url=plan.url, query=ann.params(plan, page), year=plan.year), store.NOTICES,
    )


def _one(plan, page, directory):
    if directory:
        from app.data_sources import annual_notices as ann

        def parse(raw):
            result = ann.parse(raw, plan, page)
            return result.pages, result.total, result.row_count, result

        return notice(plan, page), lambda: ann.fetch(plan, page), parse

    def parse(raw):
        pages, total, rows = em.parse(raw, *plan, page)
        return pages, total, len(rows), raw

    return statement(plan, page), lambda: em.fetch(*plan, page), parse


def pages(plan, prior, names, save, *, directory, collect):
    """A page is a receipt. Only a checked, complete sequence can become an observation."""
    group, parts, receipts = [], [], []
    top, expected, received = 1, None, 0
    try:
        while len(parts) < top:
            page = len(parts) + 1
            request, fetch, parse = _one(plan, page, directory)
            if request.key in prior:
                batch, capture = prior.pop(request.key)
                if capture.request != request or capture.error:
                    raise ValueError("unexpected raw annual page")
                receipts.append(batch)
            elif collect:
                capture = annual._fetch(request, fetch, lambda raw, parse=parse: parse(raw)[2])
                group.append(capture)
                sleep(0.55 if directory else 0.4)
                if capture.error:
                    if capture.error == "rejected_data":
                        raise RejectedPage(f"{plan} page {page} requires review")
                    raise RuntimeError(f"stopped at {plan} page {page}: {capture.error}")
            else:
                raise ValueError(f"missing {plan} page {page}")
            n, count, length, result = parse(capture.raw)
            if (
                length != capture.count or not 1 <= n <= (100 if directory else 12)
                or (expected is not None and (count != expected or n != top))
            ):
                raise ValueError(f"annual page drift for {plan} page {page}")
            top, expected = n, count
            parts.append(result)
            received += length
            if len(group) == store.MAX_GROUP:
                save(group, names)
                group = []
    finally:
        if group:
            save(group, names)
    if expected != received:
        raise ValueError("incomplete annual page sequence")
    if directory:
        from app.data_sources import annual_notices as ann
        rows = ann.complete(plan, parts)
    else:
        rows = em.parse_year(parts, *plan)
    return rows, receipts, received, top


def run(*, directory, collect):
    if directory:
        from app.data_sources import annual_notices as ann
        plans = tuple(ann.plans())
    else:
        plans = SCOPE
    for retry in range(21):
        try:
            names, prior = annual.load(store.NOTICES if directory else store.CHECKS)
            break
        except OperationalError as exc:
            if retry == 20 or "Cannot open file" not in str(exc.orig):
                raise
            sleep(2)
    print(f"plans={len(plans)} archived={len(prior)} collect={collect}", flush=True)
    buffer = annual._Buffer()
    total = requests = 0
    rejected = []
    try:
        for plan in plans:
            try:
                rows, _, n, count = pages(
                    plan, prior, names, buffer, directory=directory, collect=collect,
                )
            except RejectedPage as exc:
                rejected.append(str(exc))
                print(str(exc), flush=True)
                continue
            total += n
            requests += count
            print(f"{plan}: {n} rows, {len(rows)} mapped, {count} pages", flush=True)
        if rejected:
            raise ValueError(f"unresolved pages: {rejected}")
        if prior:
            raise ValueError("unscoped annual receipt")
    finally:
        buffer.flush(wait=True)
    print(f"validated {total} original records across {requests} pages", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", choices=("statements", "directory"))
    parser.add_argument("--collect", action="store_true", help="otherwise verify offline")
    args = parser.parse_args()
    run(directory=args.dataset == "directory", collect=args.collect)
