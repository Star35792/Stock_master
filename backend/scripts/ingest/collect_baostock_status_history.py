"""Collect BaoStock security lifecycle and daily status evidence, then publish it.

Modes (mutually exclusive):
  --collect-basic     query_stock_basic for every SH/SZ security (raw only)
  --collect-history   per-symbol tradestatus/isST daily rows (raw only, resumable)
  --publish           write market.security_status_event and delist dates from raw
  --preflight         validate all evidence and reconcile without any persistent writes
  --report            read-only summary of raw evidence and market state

Network requests only happen in the two ``--collect-*`` modes. Collection writes
raw evidence and retry audits only; ``--publish`` never touches the network.
BaoStock only covers SH/SZ stocks; Beijing Stock Exchange symbols stay unknown.
"""

from __future__ import annotations

import argparse
import io
import json
import re
import socket
import sys
from contextlib import redirect_stdout
from datetime import UTC, date, datetime
from importlib import import_module
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import create_engine, insert, text
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.data_sources.baostock_status import (
    BASIC_DATASET,
    BASIC_FIELDS,
    HISTORY_DATASET,
    SOURCE,
    STATUS_FIELDS,
    STATUS_START,
    HistoryCapture,
    fetch_basic,
    fetch_history,
    guard_connection,
    normalize_symbol,
    usable_basic,
    usable_history,
)
from app.models.market import Security
from app.models.raw import RawVendorSnapshot
from app.models.system.job_log import JobLog
from app.repositories.market.sequence_ids import reserve_sequence_ids
from app.repositories.raw import RawDailyBarImportRepository
from app.utils.duckdb_write_lock import duckdb_write_lock
from scripts.ingest.baostock_publication import (
    basic_evidence,
    checked_rows,
    digest as _digest,
    evidence,
    insert_missing,
    reconcile,
    stage,
)

CHUNK_SYMBOLS = 20
# Buffered fetches are written in one lock cycle.  Each DuckDB write lock
# release removes its PID file, and the host delete guard aborts a process
# after 50 deletions, so a 20-symbol write cadence would stop a full-market
# run halfway through.
STORE_SYMBOLS = 200
BASELINE_TUSHARE_LIST = 11234
PUBLICATION_SCOPE = "raw_only"
SYMBOL = re.compile(r"[0-9]{6}\.(SH|SZ)\Z")


def _session(path: Path, *, read_only: bool):
    engine = create_engine(
        f"duckdb:///{path.as_posix()}", connect_args={"read_only": read_only}
    )
    return engine, Session(engine)


def _content_key(payload: dict) -> str:
    return _digest({k: v for k, v in payload.items() if k != "observed_at_utc"})


def _history_keys(db: Session, symbols: set[str]) -> set[str]:
    # Filter receipt metadata before loading large snapshot bodies. The full hash
    # stays bound to the actual observation instant, independently of the content key.
    ids = db.scalars(text("""
        SELECT id FROM raw.import_batch
        WHERE source_name=:source AND dataset=:dataset AND status='success'
          AND list_has_any(CAST(json_extract(request_params,'$.symbols') AS VARCHAR[]),
                           CAST(:symbols AS VARCHAR[]))
    """), {"symbols": sorted(symbols), "source": SOURCE, "dataset": HISTORY_DATASET}).all()
    keys = set()
    for batch in ids:
        for row in db.execute(text("""
            SELECT raw_payload,row_hash FROM raw.vendor_snapshot
            WHERE batch_id=:batch AND dataset=:dataset AND source_name=:source
        """), {"batch": batch, "dataset": HISTORY_DATASET, "source": SOURCE}):
            data = row.raw_payload
            if isinstance(data, str):
                data = json.loads(data)
            if data["request"]["symbol"] in symbols:
                if _digest(data) != row.row_hash:
                    raise ValueError("history receipt integrity failure")
                keys.add(_content_key(data))
    return keys


def _login(sdk) -> bool:
    with redirect_stdout(io.StringIO()):
        result = sdk.login()
    if result.error_code != "0":
        return False
    guard_connection()
    return True


def _login_retry(sdk, attempts: int = 3) -> bool:
    import time

    for attempt in range(attempts):
        if _login(sdk):
            return True
        if attempt + 1 < attempts:
            time.sleep(5)
    return False


def _logout(sdk) -> None:
    try:
        with redirect_stdout(io.StringIO()):
            sdk.logout()
    except Exception:  # noqa: BLE001 - logout only releases a broken socket
        pass


def _lost_stocks(previous, current) -> list[str]:
    """A fresh full universe must still contain every historical stock, including delistings."""
    old, new = ({row[0] for row in rows if row[4] == "1"} for rows in (previous, current))
    return sorted(old - new)


def pending_basic_failure(db, basic):
    """Only an exact, later re-observation can clear the latest failed attempt."""
    latest = db.execute(text("""
        SELECT id,status,request_params FROM raw.import_batch
        WHERE source_name=:source AND dataset=:dataset ORDER BY id DESC LIMIT 1
    """), {"source": SOURCE, "dataset": BASIC_DATASET}).first()
    if latest is None or (basic and latest.id == basic.batch_id):
        return None
    if latest.status != "failed":
        raise ValueError("unexpected latest basic batch")
    if basic:
        audit = db.scalar(text("""
            SELECT metadata FROM metadata.job_log
            WHERE job_name='baostock_basic_revalidation' AND job_type='validate'
              AND status='success' AND batch_id=:batch
              AND json_extract_string(metadata,'$.failed_batch_id')=:failed
            ORDER BY id DESC LIMIT 1
        """), {"batch": basic.batch_id, "failed": str(latest.id)})
        if audit:
            info = json.loads(audit) if isinstance(audit, str) else audit
            payload = basic.raw_payload
            if isinstance(payload, str):
                payload = json.loads(payload)
            if (
                info["snapshot_id"] == basic.id and info["snapshot_sha256"] == basic.row_hash
                and _digest({**payload, "observed_at_utc": info["observed_at_utc"]})
                == info["response_sha256"]
            ):
                return None
            raise ValueError("basic revalidation integrity failure")
    return latest


def _reuse_basic(db, previous, payload, valid):
    basic = previous[0] if previous else None
    failed = pending_basic_failure(db, basic)
    if not valid:
        if not failed:
            return None
        basic = db.execute(text("""
            SELECT id,batch_id,row_hash,raw_payload FROM raw.vendor_snapshot
            WHERE batch_id=:batch AND source_name=:source AND dataset=:dataset
        """), {"batch": failed.id, "source": SOURCE, "dataset": BASIC_DATASET}).one()
    if not basic:
        return None
    old = basic.raw_payload
    if isinstance(old, str):
        old = json.loads(old)
    if _digest(old) != basic.row_hash:
        raise ValueError("basic receipt integrity failure")
    if _content_key(old) != _content_key(payload):
        return None
    status = "unchanged"
    if valid and failed:
        params = failed.request_params
        if isinstance(params, str):
            params = json.loads(params)
        observed = datetime.fromisoformat(payload["observed_at_utc"])
        if observed <= datetime.fromisoformat(params["observed_at_utc"]):
            raise ValueError("basic revalidation must follow the failed observation")
        now = datetime.now(UTC)
        db.add(JobLog(
            job_name="baostock_basic_revalidation", job_type="validate", status="success",
            batch_id=basic.batch_id, started_at=now, finished_at=now, rows_read=len(old["rows"]),
            metadata_={
                "failed_batch_id": failed.id, "snapshot_id": basic.id,
                "snapshot_sha256": basic.row_hash, "observed_at_utc": payload["observed_at_utc"],
                "response_sha256": _digest(payload),
            },
        ))
        db.flush()
        status = "revalidated"
    return {
        "basic": status, "snapshot_id": basic.id, "batch_id": basic.batch_id,
        "rows": len(old["rows"]), "valid": valid, "sha256": basic.row_hash,
    }


def collect_basic(path: Path) -> int:
    sdk = import_module("baostock")
    socket.setdefaulttimeout(60)
    if not _login(sdk):
        print(json.dumps({"error": "baostock login failed"}))
        return 1
    try:
        capture = fetch_basic(sdk)
    finally:
        _logout(sdk)
    with duckdb_write_lock(path.parent / "duckdb_write.lock", timeout_seconds=10):
        engine, db = _session(path, read_only=False)
        try:
            with db.begin():
                result = _store_basic(db, capture)
        finally:
            db.close()
            engine.dispose()
    print(json.dumps(result))
    return 0 if result["valid"] else 1


def _store_basic(db, capture):
    payload = capture.payload()
    valid = usable_basic(capture)
    error = None if valid else f"invalid basic: {capture.error_code} {capture.error_message}"
    previous = basic_evidence(db)
    if valid and previous and (lost := _lost_stocks(previous[1], capture.rows)):
        valid = False
        error = f"lost {len(lost)} stocks vs {previous[0].batch_id}: {lost[:5]}"
    if reused := _reuse_basic(db, previous, payload, valid):
        return reused
    digest = _digest(payload)
    repository = RawDailyBarImportRepository()
    batch = repository.create_batch(
        db,
        batch_no=f"baostock_basic_{uuid4().hex}",
        source_name=SOURCE,
        source_type="api",
        dataset=BASIC_DATASET,
        request_params={
            "endpoint": "query_stock_basic",
            "fields": BASIC_FIELDS,
            "observed_at_utc": capture.observed_at.isoformat(),
            "response_sha256": digest,
            "publication_scope": PUBLICATION_SCOPE,
            "pit_verified": False,
        },
    )
    snapshot = RawVendorSnapshot(
        batch_id=batch.id,
        source_name=SOURCE,
        dataset=BASIC_DATASET,
        snapshot_date=datetime.now(ZoneInfo("Asia/Shanghai")).date(),
        raw_payload=payload,
        row_hash=digest,
    )
    db.add(snapshot)
    db.flush()
    repository.finish_batch(
        db,
        batch,
        status="success" if valid else "failed",
        row_count=len(capture.rows),
        accepted_count=len(capture.rows) if valid else 0,
        rejected_count=0 if valid else len(capture.rows),
        error_message=error,
    )
    db.flush()
    return {
        "basic": "stored", "snapshot_id": snapshot.id, "batch_id": batch.id,
        "rows": len(capture.rows), "valid": valid, "sha256": digest, "error": error,
    }


def _universe(rows: list[list[str]], start: date, end: date) -> list[str]:
    symbols = []
    for code, _name, listed, out_date, security_type, status in rows:
        if date.fromisoformat(listed) > end:
            continue
        if security_type != "1" or not code.startswith(("sh.", "sz.")):
            continue
        if status == "0" and out_date and date.fromisoformat(out_date) < start:
            continue
        symbols.append(normalize_symbol(code))
    return sorted(set(symbols))


def _collected_symbols(
    db: Session, start: date, end: date, rows: list[list[str]]
) -> set[str]:
    """A successful request alone cannot prove that its entire window was returned."""
    sessions = {"SH": set(), "SZ": set()}
    for exchange, day in db.execute(text("""
        SELECT exchange, trade_date FROM market.trading_calendar
        WHERE is_open AND trade_date BETWEEN :start AND :end AND exchange IN ('SH','SZ')
    """), {"start": start, "end": end}):
        sessions[exchange].add(day)
    life = {normalize_symbol(r[0]): (date.fromisoformat(r[2]),
            date.fromisoformat(r[3]) if r[3] else end) for r in rows if r[4] == "1"}
    covered = set()
    gaps = {}
    for _, payload in evidence(db):
        symbol = payload["request"]["symbol"]
        if symbol not in life or symbol in covered:
            continue
        if symbol not in gaps:
            lo, hi = life[symbol]
            gaps[symbol] = {d for d in sessions[symbol[-2:]] if lo <= d <= hi}
            if not gaps[symbol]:
                del gaps[symbol]
                continue
        gaps[symbol].difference_update(day for day, _ in checked_rows(payload))
        if not gaps[symbol]:
            covered.add(symbol)
            del gaps[symbol]
    return covered


def _store_chunk(path: Path, captures: list[HistoryCapture]) -> dict:
    repository = RawDailyBarImportRepository()
    pending = []
    reused = 0
    for capture in captures:
        payload = capture.payload()
        digest = _digest(payload)
        pending.append((capture, payload, digest))
    with duckdb_write_lock(path.parent / "duckdb_write.lock", timeout_seconds=30):
        engine, db = _session(path, read_only=False)
        try:
            with db.begin():
                to_store = []
                keys = _history_keys(db, {c.symbol for c in captures})
                for capture, payload, digest in pending:
                    content = _content_key(payload)
                    if content in keys:
                        reused += 1
                        continue
                    keys.add(content)
                    to_store.append((capture, payload, digest))
                if not to_store:
                    return {"stored": 0, "reused": reused, "rows": 0, "status": "success"}
                good = [item for item in to_store if usable_history(item[0])]
                bad = [item for item in to_store if not usable_history(item[0])]
                request_params = {
                    "endpoint": "query_history_k_data_plus",
                    "fields": STATUS_FIELDS,
                    "frequency": "d",
                    "adjustflag": "3",
                    "start_date": str(min(item[0].start for item in to_store)),
                    "end_date": str(max(item[0].end for item in to_store)),
                    "publication_scope": PUBLICATION_SCOPE,
                    "pit_verified": False,
                }
                stored_rows = 0
                if good:
                    batch = repository.create_batch(
                        db,
                        batch_no=f"baostock_status_{uuid4().hex}",
                        source_name=SOURCE,
                        source_type="api",
                        dataset=HISTORY_DATASET,
                        request_params={
                            **request_params,
                            "symbols": [capture.symbol for capture, _, _ in good],
                        },
                    )
                    for capture, payload, digest in good:
                        db.add(
                            RawVendorSnapshot(
                                batch_id=batch.id,
                                source_name=SOURCE,
                                dataset=HISTORY_DATASET,
                                snapshot_date=capture.end,
                                raw_payload=payload,
                                row_hash=digest,
                            )
                        )
                    stored_rows = sum(len(capture.rows) for capture, _, _ in good)
                    repository.finish_batch(
                        db,
                        batch,
                        status="success",
                        row_count=stored_rows,
                        accepted_count=stored_rows,
                        rejected_count=0,
                    )
                if bad:
                    # Keep failure evidence in its own batch so a successful
                    # batch never carries unusable snapshots.
                    failed_batch = repository.create_batch(
                        db,
                        batch_no=f"baostock_status_{uuid4().hex}",
                        source_name=SOURCE,
                        source_type="api",
                        dataset=HISTORY_DATASET,
                        request_params={
                            **request_params,
                            "symbols": [capture.symbol for capture, _, _ in bad],
                        },
                    )
                    for capture, payload, digest in bad:
                        db.add(
                            RawVendorSnapshot(
                                batch_id=failed_batch.id,
                                source_name=SOURCE,
                                dataset=HISTORY_DATASET,
                                snapshot_date=capture.end,
                                raw_payload=payload,
                                row_hash=digest,
                            )
                        )
                    bad_rows = sum(len(capture.rows) for capture, _, _ in bad)
                    repository.finish_batch(
                        db,
                        failed_batch,
                        status="failed",
                        row_count=bad_rows,
                        accepted_count=0,
                        rejected_count=bad_rows,
                        error_message=(
                            "; ".join(
                                f"{capture.symbol}:{capture.error_code}"
                                for capture, _, _ in bad
                            )[:500]
                        ),
                    )
                errors = [f"{capture.symbol}:{capture.error_code}" for capture, _, _ in bad]
                if not bad:
                    status = "success"
                elif good:
                    status = "partial"
                else:
                    status = "failed"
                result = {
                    "stored": len(good), "reused": reused, "status": status,
                    "rows": stored_rows, "errors": errors,
                }
        finally:
            db.close()
            engine.dispose()
    return result


def collect_history(
    path: Path, *, start: date, end: date, shard_index: int, shard_count: int,
    limit: int | None, symbols: list[str] | None,
) -> int:
    if shard_count < 1 or not 0 <= shard_index < shard_count:
        raise ValueError("shard index must be within [0, shard_count)")
    engine, db = _session(path, read_only=True)
    try:
        basic = basic_evidence(db)
        if basic is None:
            print(json.dumps({"error": "no successful basic snapshot; run --collect-basic first"}))
            return 1
        _, rows = basic
        collected = _collected_symbols(db, start, end, rows)
    finally:
        db.close()
        engine.dispose()
    universe = symbols or _universe(rows, start, end)
    for symbol in universe:
        if SYMBOL.fullmatch(symbol) is None:
            raise ValueError(f"invalid symbol: {symbol}")
    pending = [symbol for symbol in universe if symbol not in collected]
    already = len(universe) - len(pending)
    pending = pending[shard_index::shard_count]
    if limit is not None:
        pending = pending[:limit]
    total = len(pending)
    print(json.dumps({
        "universe": len(universe), "already": already,
        "pending": total, "shard": [shard_index, shard_count],
    }), flush=True)
    if not pending:
        return 0
    sdk = import_module("baostock")
    socket.setdefaulttimeout(20)
    if not _login_retry(sdk):
        print(json.dumps({"error": "baostock login failed"}))
        return 1
    failed = 0
    buffer: list[HistoryCapture] = []
    done = 0
    try:
        for offset in range(0, total, CHUNK_SYMBOLS):
            chunk = pending[offset : offset + CHUNK_SYMBOLS]
            for symbol in chunk:
                capture = fetch_history(sdk, symbol, start, end)
                if not usable_history(capture):
                    # A socket timeout leaves the SDK's single connection out of
                    # sync; start a fresh session before the one retry.
                    _logout(sdk)
                    if not _login(sdk):
                        capture = HistoryCapture(
                            symbol, start, end, capture.observed_at, [], [], "login_failed", ""
                        )
                    else:
                        capture = fetch_history(sdk, symbol, start, end)
                buffer.append(capture)
            done += len(chunk)
            if len(buffer) < STORE_SYMBOLS and done < total:
                continue
            result = _store_chunk(path, buffer)
            failed += sum(1 for capture in buffer if not usable_history(capture))
            print(json.dumps({
                "done": done, "total": total,
                "stored": result["stored"], "reused": result["reused"],
                "rows": result.get("rows"), "status": result.get("status"),
                "errors": result.get("errors", []),
            }), flush=True)
            buffer = []
    finally:
        _logout(sdk)
    return 0 if failed == 0 else 2


def publish(path: Path, *, start: date, end: date, dry_run: bool = False) -> int:
    from contextlib import nullcontext

    guard = nullcontext() if dry_run else duckdb_write_lock(
        path.parent / "duckdb_write.lock", timeout_seconds=60
    )
    with guard:
        engine, db = _session(path, read_only=dry_run)
        started = datetime.now(UTC)
        try:
            with db.begin():
                db.execute(text("SET threads=2"))
                db.execute(text("SET memory_limit='4GB'"))
                db.execute(text("SET max_temp_directory_size='10GB'"))
                db.execute(text("SET preserve_insertion_order=false"))
                result = _publish(db, start=start, end=end, dry_run=dry_run)
                if not dry_run and any(result[key] for key in (
                    "missing", "missing_securities_inserted", "existing_securities_updated"
                )):
                    db.add(JobLog(
                        job_name="baostock_status_publication", job_type="normalize",
                        status="partial" if result.get("outside_lifetime") else "success",
                        batch_id=result["basic_batch_id"], started_at=started,
                        finished_at=datetime.now(UTC), rows_read=result["raw_rows"],
                        rows_inserted=result["missing"] + result["missing_securities_inserted"],
                        rows_updated=result["existing_securities_updated"],
                        rows_failed=result.get("outside_lifetime", 0),
                        metadata_=result,
                    ))
        finally:
            db.close()
            engine.dispose()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _publish(db: Session, *, start: date, end: date, dry_run: bool = False) -> dict:
    if end < start:
        raise ValueError('invalid publication window')
    basic = basic_evidence(db)
    if basic is None:
        raise ValueError("no successful basic snapshot; run --collect-basic first")
    basic_snapshot, rows = basic
    delisted: dict[str, tuple[str, date, date]] = {}
    for code, name, listed, out_date, security_type, status in rows:
        if security_type != "1" or not code.startswith(("sh.", "sz.")):
            continue
        if status != "0" or not out_date:
            continue
        symbol = normalize_symbol(code)
        delisted[symbol] = (name.strip(), date.fromisoformat(listed), date.fromisoformat(out_date))

    comparison = _compare_tushare(db, delisted)
    existing = {
        row.symbol: row
        for row in db.execute(
            text(
                "SELECT symbol, delist_date, is_active FROM market.security "
                "WHERE security_type = 'stock'"
            )
        ).all()
    }
    updated = 0

    missing = []
    for symbol, (_name, _listed, out_date) in sorted(delisted.items()):
        row = existing.get(symbol)
        if row is None:
            missing.append(symbol)
            continue
        if row.delist_date is not None and row.delist_date != out_date:
            raise ValueError(f"delist date conflict {symbol}: {row.delist_date} vs {out_date}")
        if row.delist_date is None or row.is_active:
            if dry_run:
                updated += 1
                continue
            db.execute(
                text(
                    """
                    UPDATE market.security
                    SET delist_date = :out_date, is_active = false, updated_at = now()
                    WHERE symbol = :symbol AND security_type = 'stock'
                    """
                ),
                {"symbol": symbol, "out_date": out_date},
            )
            updated += 1
    inserted = 0
    if dry_run:
        inserted = len(missing)
    elif missing:
        ids = reserve_sequence_ids(
            db,
            sequence_name="market_security_id_seq",
            max_existing_id=int(
                db.execute(text("SELECT coalesce(max(id), 0) FROM market.security")).scalar_one()
            ),
            count=len(missing),
        )
        values = []
        for symbol, row_id in zip(missing, ids, strict=True):
            name, listed, out_date = delisted[symbol]
            exchange = symbol.split(".")[1]
            values.append({
                "id": row_id,
                "symbol": symbol,
                "raw_symbol": symbol,
                "name": name,
                "security_type": "stock",
                "exchange": exchange,
                "currency": "CNY",
                "list_date": listed,
                "delist_date": out_date,
                "is_active": False,
                "source_name": "baostock_status",
            })
        for offset in range(0, len(values), 200):
            db.execute(insert(Security), values[offset : offset + 200])
        inserted = len(values)
    audit = stage(db, basic_snapshot, rows, start, end)
    initial = reconcile(db, start, end)
    if not dry_run and initial["missing"]:
        insert_missing(db, start, end)
        after = reconcile(db, start, end)
        if after != {"expected": initial["expected"], "missing": 0}:
            raise ValueError("incomplete status publication")
    db.execute(text("DROP VIEW temp.bs_expected"))
    db.execute(text("DROP TABLE temp.bs_stage"))
    return {
        "dry_run": dry_run, "start": str(start), "end": str(end), "pit_verified": False,
        "basic_snapshot_id": basic_snapshot.id, "basic_batch_id": basic_snapshot.batch_id,
        "delisted_in_basic": len(delisted),
        "existing_securities_updated": updated,
        "missing_securities_inserted": inserted,
        "tushare_cross_check": comparison,
        **audit, **initial,
    }


def _compare_tushare(db: Session, delisted: dict[str, tuple[str, date, date]]) -> dict:
    row = db.execute(
        text("SELECT raw_payload FROM raw.vendor_snapshot WHERE id = :id "
             "AND source_name='tushare' AND dataset='delist_evidence'"),
        {"id": BASELINE_TUSHARE_LIST},
    ).first()
    if row is None:
        return {"available": False}
    payload = row.raw_payload
    if isinstance(payload, str):
        payload = json.loads(payload)
    tushare = {}
    for item in payload.get("rows", []):
        code = item.get("ts_code", "")
        if SYMBOL.fullmatch(code) and item.get("delist_date"):
            raw_date = item["delist_date"]
            tushare[code] = date(
                int(raw_date[:4]), int(raw_date[4:6]), int(raw_date[6:8])
            )
    agree = sorted(s for s in delisted if s in tushare and tushare[s] == delisted[s][2])
    disagree = sorted(
        [
            {"symbol": s, "baostock": str(delisted[s][2]), "tushare": str(tushare[s])}
            for s in delisted
            if s in tushare and tushare[s] != delisted[s][2]
        ],
        key=lambda item: item["symbol"],
    )
    return {
        "available": True,
        "tushare_dated_symbols": len(tushare),
        "agree": len(agree),
        "disagree": disagree,
        "only_baostock": sorted(set(delisted) - set(tushare)),
        "only_tushare": sorted(set(tushare) - set(delisted)),
    }


def report(path: Path) -> int:
    engine, db = _session(path, read_only=True)
    try:
        basic = db.execute(
            text(
                """
                SELECT s.id, s.batch_id, s.snapshot_date, b.status,
                       json_array_length(json_extract(s.raw_payload, '$.rows'))
                FROM raw.vendor_snapshot s JOIN raw.import_batch b ON b.id = s.batch_id
                WHERE s.dataset = :dataset AND s.source_name = :source
                ORDER BY s.id DESC LIMIT 3
                """
            ),
            {"dataset": BASIC_DATASET, "source": SOURCE},
        ).all()
        history = db.execute(
            text(
                """
                SELECT b.status, count(*), sum(b.row_count), sum(b.accepted_count)
                FROM raw.import_batch b
                WHERE b.dataset = :dataset AND b.source_name = :source
                GROUP BY 1 ORDER BY 1
                """
            ),
            {"dataset": HISTORY_DATASET, "source": SOURCE},
        ).all()
        statuses = db.execute(
            text(
                "SELECT status, count(*), count(DISTINCT symbol) FROM market.security_status_event "
                "WHERE source_name = :source GROUP BY 1 ORDER BY 1"
            ),
            {"source": SOURCE},
        ).all()
        delisted = db.execute(
            text(
                "SELECT count(*) FILTER (delist_date IS NOT NULL), count(*) "
                "FROM market.security WHERE security_type = 'stock'"
            )
        ).one()
    finally:
        db.close()
        engine.dispose()
    print(json.dumps({
        "basic_snapshots": [
            {"id": r[0], "batch_id": r[1], "snapshot_date": str(r[2]), "status": r[3], "rows": r[4]}
            for r in basic
        ],
        "history_batches": [
            {"status": r[0], "batches": r[1], "rows": int(r[2] or 0), "accepted": int(r[3] or 0)}
            for r in history
        ],
        "market_status": {r[0]: {"rows": r[1], "symbols": r[2]} for r in statuses},
        "security_stock_delisted_dated": delisted[0],
        "security_stock_total": delisted[1],
    }, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--collect-basic", action="store_true")
    group.add_argument("--collect-history", action="store_true")
    group.add_argument("--publish", action="store_true")
    group.add_argument("--preflight", action="store_true")
    group.add_argument("--report", action="store_true")
    parser.add_argument("--start-date", type=date.fromisoformat, default=STATUS_START)
    parser.add_argument("--end-date", type=date.fromisoformat, default=date(2026, 12, 21))
    parser.add_argument("--shard-index", type=int, default=0)
    parser.add_argument("--shard-count", type=int, default=1)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--symbol", action="append", dest="symbols")
    args = parser.parse_args(argv)
    if args.start_date > args.end_date:
        parser.error("start date exceeds end date")
    if args.symbols and not args.collect_history:
        parser.error("--symbol applies only to --collect-history")
    path = Path(settings.metadata_db_path).resolve(strict=True)
    if args.collect_basic:
        return collect_basic(path)
    if args.collect_history:
        return collect_history(
            path,
            start=args.start_date,
            end=args.end_date,
            shard_index=args.shard_index,
            shard_count=args.shard_count,
            limit=args.limit,
            symbols=args.symbols,
        )
    if args.publish or args.preflight:
        return publish(path, start=args.start_date, end=args.end_date, dry_run=args.preflight)
    return report(path)


if __name__ == "__main__":
    sys.exit(main())
