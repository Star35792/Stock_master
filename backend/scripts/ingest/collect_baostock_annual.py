"""Read-only by default. Target previously missing, conflicting and shortlisted company years."""

import argparse
import gc
import json
import socket
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, datetime
from importlib.metadata import version
from itertools import batched
from time import sleep

from app.data_sources import baostock_annual as vendor, baostock_status
from scripts.ingest import (
    annual_crosscheck_market as statements,
    annual_evidence as store,
    collect_annual_evidence as annual,
    collect_annual_gaps as gaps,
    collect_annual_missing as missing,
)
from scripts.research import annual_stock_scope as scope

KINDS = {"profit": "query_profit_data", "cash": "query_cash_flow_data",
         "balance": "query_balance_data"}
SDK = "0.9.4"
SCOPE = "230ca5d9b9c4d3bf510a1bbdf9a54f2c6c859f2d01e3a6b7629a97400688bfac"
_, _, LIMIT, CAP = store._rules(store.BAO)


def plan(sha):
    primary = scope.read(sha)
    jobs = missing.scope()
    summary = statements.load_crosscheck(supplement=gaps.read_supplement())
    differences = {
        key for issue, keys in summary.issues().items()
        if issue.startswith(("mismatch.", "unbalanced.")) for key in keys
    }
    # Delisted names are intentionally first. Require that caller's scope file
    # matches the personal experiment and do not use any outcome to select jobs.
    ordered = tuple(dict.fromkeys([*jobs.targets, *primary, *sorted(differences)]))
    if (
        len(primary) != 567 or not differences or store.digest(ordered) != SCOPE
        or not {s for s, _ in ordered} <= set(jobs.names)
    ):
        raise ValueError("unexpected annual cross-validation population")
    return jobs.names, ordered, dict(
        gap_keys=len(jobs.targets), research_keys=len(primary), conflicting_keys=len(differences),
        stock_years=len(ordered), scope_sha256=store.digest(ordered),
    )


def request(symbol, year, kind):
    params = dict(
        symbol=symbol, code=vendor.code(symbol), year=year, quarter=4,
        endpoint=KINDS[kind], sdk=SDK,
    )
    return store.Request("baostock", kind, params, store.BAO)


def review(keys, records):
    expected = {
        request(s, y, k).key: (s, y, k) for s, y in keys for k in KINDS
    }
    rows, failures, verified, amounts = {}, Counter(), [], Counter()
    quarantined = {}
    for batch, cap in records.items():
        key = expected.get(cap.request.key)
        if key is None or request(*key) != cap.request:
            raise ValueError("unknown BaoStock annual request")
        if cap.error:
            failures[cap.error] += 1
            continue
        value = vendor.parse(cap.raw, *key)
        if key in rows or key in quarantined or cap.count != int(value is not None):
            raise ValueError("conflicting BaoStock revisions or count")
        digest = cap.packet()["response_sha256"]
        verified.append((key, batch, digest, cap.observed.isoformat()))
        # Judge a receipt against its own immutable Shanghai observation date.
        # Waiting or retrying cannot make its future publication date valid.
        received = cap.observed.astimezone(store.SH).date()
        if value is not None and value.pub_date > received:
            quarantined[key] = dict(
                symbol=key[0], year=key[1], kind=key[2], batch=batch,
                reason="publication_after_receipt", pub_date=value.pub_date.isoformat(),
                received=received.isoformat(), observed_at=cap.observed.isoformat(),
                response_sha256=digest,
            )
            continue
        rows[key] = batch, value
        if value is not None:
            amounts[key[-1]] += 1
    pending = tuple(k for k in expected.values() if k not in rows and k not in quarantined)
    isolated = [quarantined[key] for key in sorted(quarantined)]
    return rows, pending, dict(
        expected=len(expected), accepted=len(rows), values=dict(amounts),
        empty=len(rows)-amounts.total(), pending=len(pending), errors=dict(failures),
        quarantined=len(isolated), quarantine_examples=isolated[:10],
        quarantine_sha256=store.digest(isolated),
        bytes=sum(len(c.raw.encode()) for c in records.values()), batches=len(records),
        receipts_sha256=store.digest(sorted(verified)),
    )


def _offline(names, keys):
    universe, records = missing._read(lambda: store.read(store.BAO))
    if universe != names:
        raise ValueError("changed annual research universe")
    return review(keys, records)


@contextmanager
def _session():
    import baostock as bs
    from baostock.util.socketutil import SocketUtil

    if version("baostock") != SDK:
        raise ValueError("unsupported BaoStock response contract")
    old, connect = socket.getdefaulttimeout(), SocketUtil.connect

    def protected(opening, *args, **kwargs):
        # In this dedicated CLI, protect the SDK's very first login receive
        # too. Its 0.9.4 read loop otherwise spins on an early connection close.
        value = connect(opening, *args, **kwargs)
        if not baostock_status.guard_connection():
            raise ConnectionError("missing BaoStock socket")
        return value

    try:
        socket.setdefaulttimeout(20)
        SocketUtil.connect = protected
        try:
            result = bs.login()
        finally:
            SocketUtil.connect = connect
        if result.error_code != "0":
            raise RuntimeError("BaoStock session rejected")
        try:
            if not baostock_status.guard_connection():
                raise RuntimeError("unverified BaoStock socket")
            yield bs
        finally:
            bs.logout()
    finally:
        socket.setdefaulttimeout(old)


def _get(bs, symbol, year, kind):
    q = request(symbol, year, kind)
    try:
        result = getattr(bs, KINDS[kind])(code=q.params["code"], year=year, quarter=4)
    except (OSError, RuntimeError, ValueError):
        return store.Capture(q, datetime.now(UTC), "", 0, "transport_error")
    stamp = datetime.now(UTC)
    if result.error_code != "0":
        return store.Capture(q, stamp, "", 0, "api_rejection")
    try:
        payload = vendor.capture(result, symbol, year, kind)
        value = vendor.parse(payload, symbol, year, kind)
        cap = store.Capture(q, stamp, payload, int(value is not None))
        cap.packet()
        return cap
    except (TypeError, ValueError, KeyError):
        # Preserve a bounded SDK table for diagnosis. Never store logs, error
        # messages or connection details.
        table = json.dumps(
            dict(fields=result.fields, data=result.data), ensure_ascii=False, separators=(",", ":"),
        )
        if len(table.encode()) > 4096:
            table = ""
        return store.Capture(q, stamp, table, 0, "rejected_data")


def _collect(names, pending, proof):
    buffer, values = annual._Buffer(), []
    space, done = CAP-proof["bytes"], 0
    try:
        # The SDK supports multiple queries per login. Keep the same guarded
        # connection across groups and never spin on a failed login.
        with _session() as bs:
            for group in batched(pending, 256, strict=False):
                for key in group:
                    if done + proof["batches"] >= LIMIT or space < 4096:
                        raise ValueError("annual BaoStock request budget reached")
                    cap = _get(bs, *key)
                    done += 1
                    space -= len(cap.raw.encode())
                    values.append(cap)
                    if cap.error:
                        raise RuntimeError(f"stopped at {key}: {cap.error}")
                    if len(values) == store.MAX_GROUP:
                        buffer(values, names)
                        values.clear()
                    sleep(0.3)
                print("BaoStock replies", done, "of", len(pending), flush=True)
    finally:
        if values:
            buffer(values, names)
        buffer.flush(wait=True)


def load(sha, *, collect=False, limit=None):
    if limit is not None and (not collect or type(limit) is not int or not 1 <= limit <= LIMIT):
        raise ValueError("positive request limit applicable only with --collect")
    names, keys, proof = missing._read(lambda: plan(sha))
    gc.collect()
    rows, pending, details = _offline(names, keys)
    if collect and pending:
        print("cross-validation", proof, details, flush=True)
        _collect(names, pending[:limit], details)
        rows, pending, details = _offline(names, keys)
    return rows, proof | details


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sha")
    parser.add_argument("--collect", action="store_true")
    parser.add_argument("--limit", type=int)
    print(json.dumps(load(**vars(parser.parse_args()))[1], sort_keys=True))
