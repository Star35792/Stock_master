"""Fill the missing direct consolidated profit field without replacing prior evidence."""

import argparse
import json
from collections import Counter
from datetime import UTC, datetime
from itertools import product
from time import sleep
from urllib.error import HTTPError

from app.data_sources import eastmoney_direct_profit as api
from scripts.ingest import (
    annual_evidence as store,
    annual_issuer_market as guard,
    collect_annual_evidence as archive,
)

SCOPE = tuple(product(archive.YEARS, api.bulk.EXCHANGES))


def request(year, exchange, page):
    return store.Request(
        "eastmoney", "consolidated_profit", api.request_params(year, exchange, page), store.GINCOME,
    )


def _capture(y, e, p):
    q = request(y, e, p)
    try:
        raw = api.fetch(y, e, p)
    except (OSError, ValueError, RuntimeError) as exc:
        reason = "http_error" if isinstance(exc.__cause__, HTTPError) else "transport_error"
        return store.Capture(q, datetime.now(UTC), "", 0, reason)
    stamp = datetime.now(UTC)
    try:
        rows = api.parse(raw, y, e, p)[2]
    except (TypeError, KeyError, ValueError):
        obj = json.loads(raw)
        body = raw if isinstance(obj.get("result"), dict) else ""
        return store.Capture(q, stamp, body, 0, "rejected_data")
    return store.Capture(q, stamp, raw, len(rows))


def _stored():
    with guard._guard():
        names, data = store.read(store.GINCOME)
    if store.digest(names) != archive.UNIVERSE:
        raise ValueError("different historic stock scope")
    _, _, n, space = store._rules(store.GINCOME)
    earlier, errors = {}, {}
    for batch, record in data.items():
        n -= 1
        space -= len(record.raw.encode())
        if record.error:
            errors[batch] = record.error
        elif record.request.key not in earlier:
            earlier[record.request.key] = batch, record
        else:
            raise ValueError("multiple successful profit pages for one request")
    if n < 0 or space < 0:
        raise ValueError("profit archive exceeded")
    return names, earlier, errors, n, space


def load(*, persist=False):
    names, prior, errors, calls, space = _stored()
    buffer, pending, rows, receipts = archive._Buffer(), [], {}, []
    fetched = total_bytes = 0
    try:
        for year, exchange in SCOPE:
            page, expected, top, last = 1, None, 1, ""
            while page <= top:
                query = request(year, exchange, page)
                if query.key in prior:
                    batch, record = prior.pop(query.key)
                elif persist:
                    if calls < 1 or space < api.MAX_BYTES:
                        raise ValueError("direct profit collection bound")
                    record, batch = _capture(year, exchange, page), None
                    fetched += 1
                    pending.append(record)
                    calls -= 1
                    space -= len(record.raw.encode())
                    if len(pending) == store.MAX_GROUP:
                        buffer(pending, names)
                        pending.clear()
                    if record.error:
                        step = f"{year} {exchange} {page}"
                        raise RuntimeError(f"profit collection {step} {record.error}")
                    sleep(.8)
                else:
                    raise ValueError(f"missing direct profit page {year} {exchange} {page}")
                if record.request != query or record.error:
                    raise ValueError("unverified profit receipt")
                n, count, block, version = api.parse(record.raw, year, exchange, page)
                if (
                    record.count != len(block) or block[0]["SECUCODE"] <= last
                    or expected is not None and (expected != count or n != top)
                ):
                    raise ValueError("unverified or overlapping direct profit pages")
                top, expected, last = n, count, block[-1]["SECUCODE"]
                packet = record.packet()
                total_bytes += packet["bytes"]
                receipts.append((batch, query.key, packet["response_sha256"], version, len(block)))
                for item in block:
                    key = item["SECUCODE"], year
                    if key in rows:
                        raise ValueError("duplicate direct profit report")
                    rows[key] = batch, record.observed.astimezone(store.SH).date(), item
                page += 1
            if persist:
                print("profit", year, exchange, expected, "pages", len(receipts), flush=True)
        if prior:
            raise ValueError("extraneous direct profit pages")
    finally:
        if pending:
            buffer(pending, names)
        buffer.flush(wait=True)
    if fetched:
        return load()
    missing = Counter()
    for _, _, row in rows.values():
        missing.update(k for k in (*api.f10.NUMERIC["income"], api.MINORITY) if row[k] is None)
    return rows, dict(
        version="annual_direct_profit_v1", dataset=store.GINCOME, rows=len(rows), errors=errors,
        diagnostic_only=True, research_only=True, automatic_promotion=False, pit_verified=False,
        pages=len(receipts), bytes=total_bytes, missing=dict(missing),
        receipts_sha256=store.digest(receipts), keys_sha256=store.digest(sorted(rows)),
        observations_sha256=store.digest([(k, *rows[k]) for k in sorted(rows)]),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect", action="store_true")
    _, result = load(persist=parser.parse_args().collect)
    print(json.dumps(result, ensure_ascii=False))
