"""Refresh SH/SZ stock statuses for a short explicit interval. No security-master writes."""

import argparse
import hashlib
import json
import socket
from collections import Counter
from contextlib import nullcontext
from datetime import UTC, date, datetime, time, timedelta
from importlib import import_module
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.config.settings import settings
from app.data_sources.baostock_status import (
    DAILY_DATASET,
    SOURCE,
    daily_flags,
    fetch_daily,
    normalize_symbol,
)
from app.models.raw import RawVendorSnapshot
from app.models.system.job_log import JobLog
from app.repositories.raw import RawDailyBarImportRepository
from app.repositories.warm_layer import WarmLayerStore
from app.utils.duckdb_write_lock import duckdb_write_lock
from scripts.ingest import baostock_publication as pub
from scripts.ingest.collect_baostock_status_history import (
    _content_key,
    _login_retry,
    _logout,
    _session,
    pending_basic_failure,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")


def _decode(value):
    return json.loads(value) if isinstance(value, str) else value


def _sessions(db, start, end):
    if not 0 <= (end - start).days < 31:
        raise ValueError("expected 1 to 31 consecutive calendar days")
    days = [start + timedelta(days=n) for n in range((end - start).days + 1)]
    rows = db.execute(
        text("""
        SELECT exchange,trade_date,is_open FROM market.trading_calendar
        WHERE exchange IN ('SH','SZ') AND trade_date BETWEEN :start AND :end
    """),
        dict(start=start, end=end),
    ).all()
    calendar = {(ex, d): opened for ex, d, opened in rows}
    # This installation omits weekends. Never infer a missing weekday or a
    # missing row for just one of the two exchanges to be a market closure.
    days = [d for d in days if d.weekday() < 5 or ("SH", d) in calendar or ("SZ", d) in calendar]
    if (
        len(calendar) != len(rows)
        or len(rows) != 2 * len(days)
        or any(calendar["SH", d] != calendar["SZ", d] for d in days)
    ):
        raise ValueError("incomplete or divergent exchange calendars")
    sessions = [d for d in days if calendar["SH", d]]
    if not sessions:
        raise ValueError("no open sessions")
    return sessions


def _verify_metadata(db, row, payload, request):
    count = db.scalar(
        text("SELECT count(*) FROM raw.vendor_snapshot WHERE batch_id=:batch"),
        dict(batch=row.batch_id),
    )
    if (
        count != 1
        or pub.digest(payload) != row.row_hash
        or request.get("response_sha256") != row.row_hash
        or request.get("observed_at_utc") != payload["observed_at_utc"]
        or any(request.get(k) != v for k, v in payload["request"].items())
    ):
        raise ValueError(f"status receipt integrity failure {row.id}")


def _receipts(db, day, *, include_failures=False, finished_before=None):
    if finished_before is not None and finished_before.utcoffset() is None:
        raise ValueError("expected a timezone-aware receipt cutoff")
    rows = db.execute(
        text("""
        SELECT s.id,s.batch_id,s.row_hash,s.raw_payload,b.request_params,b.status,
               b.row_count,b.accepted_count,b.rejected_count
        FROM raw.vendor_snapshot s JOIN raw.import_batch b ON s.batch_id=b.id
        WHERE s.source_name=:source AND s.dataset=:dataset AND s.snapshot_date=:day
          AND b.source_name=s.source_name AND b.dataset=s.dataset
          AND (b.status='success' OR :failures)
          AND (:all_times OR b.finished_at < :cutoff)
        ORDER BY s.id
    """),
        dict(
            source=SOURCE, dataset=DAILY_DATASET, day=day, failures=include_failures,
            all_times=finished_before is None, cutoff=finished_before,
        ),
    )
    for row in rows.all():
        payload = _decode(row.raw_payload)
        request = _decode(row.request_params)
        _verify_metadata(db, row, payload, request)
        if row.row_count != len(payload["rows"]) or (
            row.status == "success" and (row.accepted_count != row.row_count or row.rejected_count)
        ):
            raise ValueError(f"daily receipt integrity failure {row.id}")
        yield row, payload


def _store(db, day, payload):
    try:
        flags = daily_flags(payload, day)
        _, rows = _basic(db)
        master, universe, _ = _master(db, rows, day)
        _check_day(master, universe, day, flags)
        _check_observation(day, payload)
        error = None
    except (ValueError, TypeError, KeyError) as exc:
        error = str(exc)
    key = _content_key(payload)
    for row, old in _receipts(db, day, include_failures=True):
        if _content_key(old) == key and row.status == ("failed" if error else "success"):
            return dict(batch_id=row.batch_id, status=row.status, reused=True)
    sha = pub.digest(payload)
    repo = RawDailyBarImportRepository()
    batch = repo.create_batch(
        db,
        batch_no="baostock_daily_" + uuid4().hex,
        source_name=SOURCE,
        source_type="api",
        dataset=DAILY_DATASET,
        request_params=dict(
            **payload["request"],
            response_sha256=sha,
            observed_at_utc=payload["observed_at_utc"],
            publication_scope="raw_only",
            pit_verified=False,
        ),
    )
    db.add(
        RawVendorSnapshot(
            batch_id=batch.id,
            source_name=SOURCE,
            dataset=DAILY_DATASET,
            snapshot_date=day,
            raw_payload=payload,
            row_hash=sha,
        )
    )
    n = len(payload["rows"])
    repo.finish_batch(
        db,
        batch,
        status="failed" if error else "success",
        row_count=n,
        accepted_count=0 if error else n,
        rejected_count=n if error else 0,
        error_message=error,
    )
    db.flush()
    return dict(batch_id=batch.id, status=batch.status, reused=False)


def collect(path, start, end):
    engine, db = _session(path, read_only=True)
    try:
        days = _sessions(db, start, end)
    finally:
        db.close()
        engine.dispose()
    if datetime.now(SHANGHAI) < datetime.combine(days[-1], time(15), SHANGHAI):
        raise ValueError("market has not closed for the requested sessions")
    sdk = import_module("baostock")
    history = import_module("baostock.security.history")
    socket.setdefaulttimeout(90)
    results = {}
    for day in days:
        if not _login_retry(sdk):
            raise RuntimeError(f"login failed before {day}")
        try:
            payload = fetch_daily(history, day)
        finally:
            _logout(sdk)
        with duckdb_write_lock(path.parent / "duckdb_write.lock", timeout_seconds=30):
            engine, db = _session(path, read_only=False)
            try:
                with db.begin():
                    results[str(day)] = _store(db, day, payload)
            finally:
                db.close()
                engine.dispose()
    return results


def _check_observation(day, payload):
    if datetime.fromisoformat(payload["observed_at_utc"]) < datetime.combine(
        day, time(15), SHANGHAI
    ):
        raise ValueError(f"premature observation {day}")


def _daily(db, day):
    return _daily_from_receipts(day, list(_receipts(db, day)))


def _daily_from_receipts(day, receipts):
    if not receipts:
        raise ValueError(f"missing daily receipt {day}")
    row, payload = receipts[0]
    flags = daily_flags(payload, day)
    _check_observation(day, payload)
    for _, other in receipts[1:]:
        _check_observation(day, other)
        if daily_flags(other, day) != flags:
            raise ValueError(f"conflicting daily receipts {day}")
    return flags, dict(
        batch_id=row.batch_id,
        snapshot_id=row.id,
        sha256=row.row_hash,
        observed_at_utc=payload["observed_at_utc"],
    )


def _check_keys(label, actual, expected):
    if actual != expected:
        raise ValueError(
            f"{label}: missing {sorted(expected - actual)[:5]}, "
            f"extra {sorted(actual - expected)[:5]}"
        )


def _master(db, rows, end):
    master = {
        s: (start, stop, active)
        for s, start, stop, active in db.execute(
            text("""
        SELECT symbol,list_date,delist_date,is_active FROM market.security
        WHERE security_type='stock' AND right(symbol,3) IN ('.SH','.SZ') ORDER BY symbol
    """)
        )
    }
    universe = {
        normalize_symbol(code): (
            date.fromisoformat(start),
            date.fromisoformat(out) if out else None,
        )
        for code, _, start, out, kind, _ in rows
        if kind == "1"
    }
    unknown = sorted(s for s, (start, out, _) in master.items() if not start and not out)
    local = {s for s, (start, _, _) in master.items() if start and start <= end}
    remote = {s for s, (start, _) in universe.items() if start <= end}
    _check_keys("stock master", remote, local)
    for s, (start, out, active) in master.items():
        if (not start and out) or (
            s in local and (out != universe[s][1] or active != (out is None))
        ):
            raise ValueError(f"security master would need a change: {s}")
    return master, universe, unknown


def _check_day(master, universe, day, flags):
    listed = {s for s, (lo, hi, _) in master.items() if lo and lo <= day and (not hi or day <= hi)}
    source = {s for s, (lo, hi) in universe.items() if lo <= day and (not hi or day <= hi)}
    _check_keys(f"listed {day}", source, listed)
    _check_keys(f"observed {day}", flags.keys(), listed)


def _basic(db):
    baseline = pub.basic_evidence(db)
    if not baseline:
        raise ValueError("missing successful basic receipt")
    basic, rows = baseline
    if pending_basic_failure(db, basic):
        raise ValueError("latest basic receipt is not successful")
    request = db.scalar(
        text("SELECT request_params FROM raw.import_batch WHERE id=:id"), dict(id=basic.batch_id)
    )
    _verify_metadata(db, basic, _decode(basic.raw_payload), _decode(request))
    return basic, rows


def _stage(db, start, end, bars, release):
    sessions = _sessions(db, start, end)
    basic, rows = _basic(db)
    overlaps = db.scalar(
        text("""
        SELECT count(*) FROM raw.import_batch WHERE source_name=:source AND dataset=:dataset
        AND status='success'
        AND coalesce(try_cast(json_extract_string(request_params,'$.end_date') AS DATE),:hi)>=:lo
        AND coalesce(try_cast(json_extract_string(request_params,'$.start_date') AS DATE),:lo)<=:hi
    """),
        dict(source=SOURCE, dataset=pub.HISTORY_DATASET, lo=start, hi=end),
    )
    if overlaps:
        raise ValueError("overlap with per-symbol history; reconcile separately")
    master, universe, unknown = _master(db, rows, end)
    db.execute(
        text(
            "CREATE TEMP TABLE bs_stage "
            "(symbol VARCHAR,trade_date DATE,batch_id BIGINT,flag UTINYINT)"
        )
    )
    daily = {}
    if not bars or {d for d, _ in bars} - set(sessions):
        raise ValueError("calendar and bar dates differ")
    for day in sessions:
        flags, info = _daily(db, day)
        _check_day(master, universe, day, flags)
        tradable = {s for s, (trade, _) in flags.items() if trade == "1"}
        _check_keys(f"trusted bars {day}", {s for d, s in bars if d == day}, tradable)
        delisted = {s for s, (_, out, _) in master.items() if out and out < day}
        values = [(s, info["batch_id"], pub.FLAGS[v]) for s, v in sorted(flags.items())]
        values.extend((s, basic.batch_id, 4) for s in sorted(delisted))
        symbols, batches, states = zip(*values, strict=True)
        db.execute(
            text("""
            INSERT INTO bs_stage SELECT unnest(CAST(:symbols AS VARCHAR[])),:day,
                unnest(CAST(:batches AS BIGINT[])),unnest(CAST(:flags AS UTINYINT[]))
        """),
            dict(symbols=list(symbols), day=day, batches=list(batches), flags=list(states)),
        )
        counts = Counter(states)
        daily[str(day)] = dict(
            **info,
            observed=len(flags),
            normal=counts[0],
            st=counts[1],
            suspended=counts[2] + counts[3],
            suspended_st=counts[3],
            delisted=counts[4],
        )
    pub.prepare_expected(db, basic, universe, start, end)
    return dict(
        start=str(start),
        end=str(end),
        release=release,
        pit_verified=False,
        basic_batch_id=basic.batch_id,
        basic_snapshot_id=basic.id,
        basic_sha256=basic.row_hash,
        master_sha256=pub.digest({k: [str(lo), str(hi), a] for k, (lo, hi, a) in master.items()}),
        unknown_list_dates=unknown,
        daily=daily,
        observations=sum(d["observed"] for d in daily.values()),
        trusted_keys_sha256=pub.digest([[str(d), s] for d, s in sorted(bars)]),
        **pub.reconcile(db, start, end),
    )


def refresh(db, start, end, bars, release, approval=None, *, lineage=None):
    """Pin the exact preflight inputs and insert count in the same transaction as the audit."""
    started = datetime.now(UTC)
    report = _stage(db, start, end, bars, release)
    report["release_lineage"] = lineage
    plan = pub.digest(report)
    if approval is not None and approval != plan:
        raise ValueError("preflight changed; no rows published")
    report.update(plan_sha256=plan, inserted=0)
    if approval is not None and report["missing"]:
        pub.insert_missing(db, start, end)
        if pub.reconcile(db, start, end) != dict(expected=report["expected"], missing=0):
            raise ValueError("incomplete incremental status publication")
        report["inserted"] = report["missing"]
        log = JobLog(
            job_name="baostock_daily_status_publication",
            job_type="normalize",
            batch_id=report["basic_batch_id"],
            started_at=started,
            finished_at=datetime.now(UTC),
            status="success",
            rows_read=report["observations"],
            rows_inserted=report["inserted"],
            metadata_=dict(report),
        )
        db.add(log)
        db.flush()
        report["job_id"] = log.id
    db.execute(text("DROP VIEW temp.bs_expected"))
    db.execute(text("DROP TABLE temp.bs_stage"))
    return report


def trusted_bars(store, release, start, end):
    with store.connect(release_tag=release, attach_control=False) as warm:
        warm.execute("SET threads=2")
        warm.execute("SET memory_limit='2GB'")
        warm.execute("SET max_temp_directory_size='0B'")
        rows = warm.execute(
            """
            SELECT trade_date,symbol FROM market.daily_bar
            WHERE trade_date BETWEEN ? AND ? AND security_type='stock'
              AND right(symbol,3) IN ('.SH','.SZ') AND adjust_type='none'
              AND quality_status='trusted' AND NOT is_suspect AND NOT is_suspended
        """,
            [start, end],
        ).fetchall()
    if len(rows) != len(set(rows)):
        raise ValueError("duplicate warm stock dates")
    return set(rows)


def _lineage(store, release):
    if not release:
        raise ValueError("missing fixed release")
    lineage = {}
    for tag in store.release_lineage(release):
        raw = (store.release_path(tag) / "export_summary.json").read_bytes()
        data = json.loads(raw)
        if data.get("release_tag") != tag or data.get("all_ok") is not True:
            raise ValueError(f"unverified release {tag}")
        lineage[tag] = hashlib.sha256(raw).hexdigest()
    if release not in lineage:
        raise ValueError("missing release lineage")
    return lineage


def run(path, start, end, release, approval=None):
    store = WarmLayerStore()
    if not 0 <= (end - start).days < 31:
        raise ValueError("expected 1 to 31 consecutive calendar days")
    guard = (
        nullcontext()
        if approval is None
        else duckdb_write_lock(path.parent / "duckdb_write.lock", timeout_seconds=60)
    )
    with guard:
        lineage = _lineage(store, release)
        bars = trusted_bars(store, release, start, end)
        if _lineage(store, release) != lineage:
            raise ValueError("release lineage changed during preflight")
        engine, db = _session(path, read_only=approval is None)
        try:
            with db.begin():
                db.execute(text("SET threads=2"))
                db.execute(text("SET memory_limit='3GB'"))
                db.execute(text("SET max_temp_directory_size='0B'"))
                return refresh(db, start, end, bars, release, approval, lineage=lineage)
        finally:
            db.close()
            engine.dispose()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--collect", action="store_true")
    mode.add_argument("--preflight", action="store_true")
    mode.add_argument("--publish", metavar="PLAN_SHA256")
    parser.add_argument("--start-date", type=date.fromisoformat, required=True)
    parser.add_argument("--end-date", type=date.fromisoformat, required=True)
    parser.add_argument("--release")
    args = parser.parse_args(argv)
    path = Path(settings.metadata_db_path).resolve(strict=True)
    if args.collect:
        result = collect(path, args.start_date, args.end_date)
        print(json.dumps(result))
        return int(any(r["status"] != "success" for r in result.values()))
    if not args.release:
        parser.error("provide a fixed --release for bar coverage checks")
    result = run(path, args.start_date, args.end_date, args.release, args.publish)
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
