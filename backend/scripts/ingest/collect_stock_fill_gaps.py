"""Collect frozen missing raw evidence, by single day or exact contiguous sessions."""

import argparse
import json
import socket
from datetime import datetime
from hashlib import sha256
from importlib import import_module
from itertools import batched
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.utils.duckdb_write_lock import duckdb_write_lock
from scripts.ingest import collect_baostock_execution_evidence as vendor
from scripts.ingest.baostock_daily_status import DAILY_DATASET
from scripts.research import audit_stock_fill_evidence as audit


def groups(report):
    """Missing shrinks on restart. Only the original 51 keys can ever be requested."""
    missing = report["missing_keys"]
    seen = [(row["symbol"], row["day"]) for row in report["targeted"]]
    keys = sorted(missing + seen, key=lambda key: (key[1], key[0]))
    if (
        report["trades_sha256"] != audit.TRADES or len(keys) != len(set(keys))
        or audit.replay.digest(keys) != audit.GAP_SHA256
    ):
        raise ValueError("changed collection scope")
    return [
        batch for day in sorted(audit.MISSING)
        for batch in batched(
            (vendor.Request(s, d, d, "d") for s, d in missing if d == day), 8, strict=False,
        )
    ]


def preflight_sessions(conn, group):
    """Check each range under the same write lock as the eventual insert."""
    if not 1 <= len(group) <= 8 or not all(isinstance(r, vendor.SessionRequest) for r in group):
        raise ValueError("expected at most eight session requests")
    seen = set()
    for request in group:
        keys = {(request.symbol, d) for d in request.sessions}
        if seen & keys:
            raise ValueError("overlap in group")
        seen.update(keys)
        dates = dict(first=request.start, last=request.end)
        calendar = conn.execute(text("""
            SELECT exchange,trade_date FROM market.trading_calendar
            WHERE exchange IN ('SH','SZ') AND is_open AND trade_date BETWEEN :first AND :last
            ORDER BY exchange,trade_date
        """), dates).all()
        if calendar != [(e, d) for e in ("SH", "SZ") for d in request.sessions]:
            raise ValueError("request differs from exchange sessions")
        if conn.scalar(text("""
            SELECT count(*) FROM raw.import_batch b JOIN raw.vendor_snapshot v ON v.batch_id=b.id
            WHERE b.source_name=:source AND b.dataset=:daily AND b.status='success'
              AND v.snapshot_date BETWEEN :first AND :last
        """), dict(**dates, source=vendor.SOURCE, daily=DAILY_DATASET)):
            raise ValueError("new whole-day evidence, rerun audit")
        if conn.scalar(text("""
            SELECT count(*) FROM raw.import_batch
            WHERE source_name=:source AND dataset=:dataset AND status='success'
              AND json_extract_string(request_params, '$.frequency')='d'
              AND json_extract_string(request_params, '$.symbol')=:symbol
              AND json_extract_string(request_params, '$.start_date')<=:last
              AND json_extract_string(request_params, '$.end_date')>=:first
        """), dict(
            source=vendor.SOURCE, dataset=vendor.DATASET, symbol=request.symbol,
            first=str(request.start), last=str(request.end),
        )):
            raise ValueError("overlapping prior evidence, rerun audit")


def preflight(conn, group):
    if any(isinstance(r, vendor.SessionRequest) for r in group):
        return preflight_sessions(conn, group)
    if (
        not 1 <= len(group) <= 8 or len(set(group)) != len(group)
        or any(r.frequency != "d" or r.start != r.end or r.end != group[0].start for r in group)
    ):
        raise ValueError("expected at most eight distinct single-day requests")
    day = group[0].start
    if conn.scalar(text("""
        SELECT count(*) FROM raw.import_batch b
        JOIN raw.vendor_snapshot v ON v.batch_id=b.id
        WHERE b.source_name=:source AND b.dataset=:daily AND b.status='success'
          AND v.snapshot_date=:day
    """), dict(source=vendor.SOURCE, daily=DAILY_DATASET, day=day)):
        raise ValueError("new successful whole-day evidence, rerun audit")
    for request in group:
        if conn.scalar(text("""
            SELECT count(*) FROM raw.import_batch
            WHERE source_name=:source AND dataset=:dataset AND status='success'
              AND json_extract_string(request_params, '$.frequency')='d'
              AND json_extract_string(request_params, '$.symbol')=:symbol
              AND json_extract_string(request_params, '$.start_date')<=:day
              AND json_extract_string(request_params, '$.end_date')>=:day
        """), dict(
            source=vendor.SOURCE, dataset=vendor.DATASET, symbol=request.symbol, day=str(day),
        )):
            raise ValueError("overlapping successful receipt, rerun audit")


def capture_group(conn, sdk, group):
    # Reserve the physical writer connection, but start the write transaction
    # only after collection. DuckDB now() is bound to the transaction start.
    with conn.begin():
        preflight(conn, group)
    captures = []
    for request in group:
        response = vendor.fetch(sdk, request)
        captures.append(response)
        if not vendor._usable(response):
            break
    with Session(bind=conn) as db, db.begin():
        stored = [vendor.store(db, response) for response in captures]
    with conn.begin():
        for record, capture in zip(stored, captures, strict=True):
            row = conn.execute(text("""
                SELECT b.status, b.row_count, b.accepted_count, b.rejected_count,
                       v.row_hash, b.finished_at, b.request_params, v.raw_payload, v.snapshot_date
                FROM raw.import_batch b JOIN raw.vendor_snapshot v ON v.batch_id=b.id
                WHERE b.id=:batch AND v.id=:snapshot AND b.source_name=:source
                  AND b.dataset=:dataset AND v.source_name=b.source_name AND v.dataset=b.dataset
            """), dict(
                batch=record["batch_id"], snapshot=record["snapshot_id"],
                source=vendor.SOURCE, dataset=vendor.DATASET,
            )).one()
            good, n = record["valid_response"], record["rows"]
            params = json.loads(row[6]) if isinstance(row[6], str) else row[6]
            payload = json.loads(row[7]) if isinstance(row[7], str) else row[7]
            content = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
            if (
                tuple(row[:4]) != ("success" if good else "failed", n, n if good else 0,
                                   0 if good else n)
                or record["sha256"] != row[4] or params["response_sha256"] != row[4]
                or sha256(content.encode()).hexdigest() != row[4] or payload != capture.payload()
                or row[8] != capture.request.end or params.get("research_scope") != "raw_only"
                or params.get("pit_verified") is not False
                or any(params.get(k) != v for k, v in capture.request.parameters().items())
                or not params["observed_at_utc"]
                or datetime.fromisoformat(params["observed_at_utc"]) > row[5]
            ):
                raise ValueError("raw readback mismatch")
    return stored


def collect(report, sdk):
    return _append_groups(groups(report), sdk)


def _append_groups(pending, sdk):
    """Only callers with frozen collection scopes construct pending requests."""
    if not pending:
        return
    path = Path(settings.metadata_db_path).resolve(strict=True)
    old_timeout = socket.getdefaulttimeout()
    socket.setdefaulttimeout(8)
    try:
        if sdk.login().error_code != "0":
            raise RuntimeError("provider login failed before collection")
        try:
            for group in pending:
                with duckdb_write_lock(path.parent / "duckdb_write.lock", timeout_seconds=10):
                    engine = create_engine(f"duckdb:///{path.as_posix()}")
                    try:
                        with engine.connect() as conn:
                            rows = capture_group(conn, sdk, group)
                    finally:
                        engine.dispose()
                print(json.dumps(rows, separators=(",", ":")), flush=True)
                if not all(r["valid_response"] for r in rows):
                    raise RuntimeError("failed receipt retained, stopped before next request")
        finally:
            sdk.logout()
    finally:
        socket.setdefaulttimeout(old_timeout)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect", action="store_true", help="Append missing raw receipts")
    args = parser.parse_args()
    report = audit.run()
    pending = groups(report)
    print(json.dumps(dict(batches=len(pending), missing=sum(map(len, pending)))), flush=True)
    if args.collect and pending:
        collect(report, import_module("baostock"))
        if groups(audit.run()):
            raise RuntimeError("incomplete post-collection audit")


if __name__ == "__main__":
    main()
