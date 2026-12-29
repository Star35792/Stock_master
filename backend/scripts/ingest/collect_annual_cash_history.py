"""Bounded, issuer-pinned distribution comparison. No price, order or signal access."""

import argparse
import json
from datetime import UTC, datetime
from hashlib import sha256
from time import sleep

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.data_sources import annual_cash_history as source
from app.models.raw import ImportBatch, RawVendorSnapshot
from scripts.ingest import (
    annual_evidence as store,
    annual_issuer_market as trial,
    collect_annual_evidence as archive,
    collect_cninfo_annual as scopes,
)
from scripts.research import annual_stock_scope, bank_stock_scope

PILOT = (
    "000001.SZ", "000002.SZ", "000333.SZ", "600028.SH",
    "600519.SH", "601288.SH", "601398.SH", "601939.SH",
)


def targets():
    ordinary = annual_stock_scope.read(scopes.PRIMARY)
    banks = bank_stock_scope.read(scopes.BANK)
    keys = set(ordinary) | set(banks)
    symbols = tuple(sorted({s for s, _ in keys}))
    if (
        len(keys) != 691 or len(symbols) != 138
        or not all((s, year) in keys for s in PILOT for year in range(2023, 2026))
    ):
        raise ValueError("changed company or period scope")
    return symbols


def request(symbol):
    return store.Request(
        "eastmoney", "share_distribution_history", dict(
            symbol=symbol, params=source.params(symbol), url=source.em.HOST+source.em.PATH,
        ), store.CASH_PLANS,
    )


def _legacy(db, names):
    # Reuse the archived projection when present. It is a vendor snapshot,
    # not proof of an original disclosure or the provider's original precision.
    rv = RawVendorSnapshot
    found = {}
    query = select(rv).where(
        rv.dataset == "corporate_action_evidence", rv.source_name == "eastmoney_via_akshare",
        rv.raw_payload["symbol"].as_string().in_(names),
    )
    for obj in db.scalars(query):
        body = obj.raw_payload
        batch = db.get(ImportBatch, obj.batch_id)
        if batch is None or not isinstance(batch.request_params, dict):
            raise ValueError("missing legacy distribution batch")
        params = batch.request_params
        content = {k: body[k] for k in ("symbol", "endpoint", "rows")}
        symbol = content["symbol"]
        digest = sha256(json.dumps(
            content, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
        ).encode()).hexdigest()
        try:
            observed = datetime.fromisoformat(body["observed_at_utc"])
        except (ValueError, TypeError, KeyError) as exc:
            raise ValueError("invalid legacy distribution clock") from exc
        if (
            symbol not in names or batch.id != obj.batch_id
            or batch.source_name != obj.source_name or obj.source_name != "eastmoney_via_akshare"
            or batch.source_type != "akshare" or batch.dataset != obj.dataset
            or obj.dataset != "corporate_action_evidence" or batch.status != "success"
            or params.get("symbol") != symbol or params.get("endpoint") != content["endpoint"]
            or params.get("response_sha256") != digest or params.get("pit_verified") is not False
            or params.get("publication_scope") != "raw_only" or params.get("unchanged") is not False
            or not body.get("source_version")
            or params.get("source_version") != body["source_version"]
            or params.get("observed_at_utc") != body["observed_at_utc"]
            or observed.tzinfo is None or observed.utcoffset() != UTC.utcoffset(observed)
            or observed.astimezone(store.SH).date() != obj.snapshot_date
        ):
            raise ValueError("unverified legacy distribution batch")
        if (
            digest != obj.row_hash or content["endpoint"] != "stock_fhps_detail_em"
            or symbol in found or body.get("pit_verified") is not False
            or not isinstance(body["rows"], list) or not 0 < len(body["rows"]) <= source.LIMIT
            or any(not isinstance(row, dict) for row in body["rows"])
            or batch.row_count != len(body["rows"]) or batch.rejected_count != 0
            or batch.accepted_count != batch.row_count
        ):
            raise ValueError("unverified legacy distribution evidence")
        found[symbol] = ("legacy", obj.batch_id, digest, body["rows"])
    return found


def _verify(names, present, records):
    rejected = {}
    for batch, cap in records.items():
        q = cap.request
        symbol = q.params["symbol"]
        if symbol not in names or q != request(symbol):
            raise ValueError("foreign distribution request")
        if cap.error:
            rejected[batch] = cap.error
            continue
        rows = source.envelope(symbol, cap.raw)
        if cap.count != len(rows) or symbol in present:
            raise ValueError("duplicate distribution version or incomplete history")
        present[symbol] = ("native", batch, cap.packet()["response_sha256"], rows)
    return present, rejected


def load(*, full=False):
    allowed = targets()
    with trial._guard():
        names, records = store.read(store.CASH_PLANS)
        with store.control() as con, Session(bind=con) as db:
            legacy = _legacy(db, allowed)
    if store.digest(names) != archive.UNIVERSE:
        raise ValueError("changed share population")
    known, rejected = _verify(allowed, legacy, records)
    selected = allowed if full else PILOT
    found = {s: known[s] for s in selected if s in known}
    missing = sorted(set(selected)-found.keys())
    _, _, max_batches, max_bytes = store._rules(store.CASH_PLANS)
    space = max_bytes - sum(len(cap.raw.encode()) for cap in records.values())
    return names, found, dict(
        research_only=True, pit_verified=False, diagnostic_only=True, expected=len(selected),
        missing=missing, rejected=rejected, archived=len(found),
        reused=sum(v[0] == "legacy" for v in found.values()),
        rows=sum(len(v[3]) for v in found.values()),
        remaining_batches=max_batches-len(records), remaining_bytes=space,
        receipts_sha256=store.digest([(s, *v[:3]) for s, v in sorted(found.items())]),
    )


def collect(*, persist=False, full=False, limit=None):
    if limit is not None and (type(limit) is not int or not 1 <= limit <= 138):
        raise ValueError("invalid issuer limit")
    names, _, proof = load(full=full)
    if not persist or not proof["missing"]:
        return proof
    pending = []
    batches, space = proof["remaining_batches"], proof["remaining_bytes"]
    try:
        for symbol in proof["missing"][:limit]:
            if batches < 1 or space < 500_000:
                raise ValueError("distribution evidence retention budget exhausted")
            cap = archive._fetch(
                request(symbol), lambda s=symbol: source.fetch(s),
                lambda raw, s=symbol: len(source.envelope(s, raw)),
            )
            pending.append(cap)
            batches -= 1
            space -= len(cap.raw.encode())
            if cap.error:
                raise RuntimeError(f"distribution query stopped for {symbol}: {cap.error}")
            if len(pending) >= 8:
                archive._save(pending, names)
                pending.clear()
            sleep(0.65)
    finally:
        if pending:
            archive._save(pending, names)
    return load(full=full)[2]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect", action="store_true")
    parser.add_argument("--all-issuers", dest="full", action="store_true")
    parser.add_argument("--limit", type=int)
    options = parser.parse_args()
    print(json.dumps(collect(
        persist=options.collect, full=options.full, limit=options.limit,
    ), ensure_ascii=False))
