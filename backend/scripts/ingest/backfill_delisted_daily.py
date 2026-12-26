"""Backfill delisted-stock daily bars for the 2022-01-01..2024-04-23 replay window.

``--collect`` is the only mode that contacts Tushare or writes raw/market;
``--verify`` and ``--plan`` are read-only. Every request keeps an immutable raw
receipt, each window is a short transaction under the DuckDB writer lock, and the
publication is idempotent so an interrupted run can be resumed safely.

Scope (P0-1, user-confirmed 2026-12-26): only the in-window history of the 95
symbols, from max(list_date, 2022-01-01) to the per-symbol LTD proxy.
"""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from time import sleep
from typing import Any
from uuid import uuid4

import duckdb
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.data_sources.delist_probe import FIELDS
from app.models.raw import ImportBatch, RawDailyBar, RawVendorSnapshot
from app.repositories.market.daily_bar import DailyBarRepository
from app.repositories.raw.daily_bar_import import RawDailyBarImportRepository
from app.services.delist_probe import _trade, capture, digest, records
from app.utils.duckdb_write_lock import DuckDbWriteLockTimeout, duckdb_write_lock

WINDOW_START = date(2022, 1, 1)
WINDOW_END = date(2024, 4, 23)
# Year-long windows: Tushare `daily` returns ~242 rows for one stock-year,
# well under MAX_BYTES (64 KB) and the explicit provider row bound below.
# The legacy probe's 31-day window was designed to detect post-delisting data,
# not to fetch full history; reusing it inflated the request count 5x.
WINDOW_DAYS = 365
MAX_ROWS_PER_WINDOW = 512
DATASET = "delist_daily_backfill"
SOURCE = "tushare"
SOURCE_REF = "aiDoc/data/20261226-1700-delisted-reason-classification-and-backfill-policy.md"
REPO_ROOT = Path(__file__).resolve().parents[3]
CLASSIFICATION_DOC = REPO_ROOT / "aiDoc" / "data" / (
    "20261226-1700-delisted-reason-classification-and-backfill-policy.md"
)
REASON_LABELS = {
    "吸收合并退市": "merger_delisting",
    "主动退市": "voluntary_delisting",
    "强制退市": "forced_delisting",
}
DOC_ROW = re.compile(r"^\|\s*(\d{6}\.(?:SH|SZ))\s*\|")


@dataclass(frozen=True)
class Window:
    symbol: str
    start: date
    end: date
    ltd: date
    reason: str
    subtype: str | None
    evidence: str

    @property
    def key(self) -> tuple[str, str, str]:
        return (
            self.symbol,
            self.start.strftime("%Y%m%d"),
            self.end.strftime("%Y%m%d"),
        )


@dataclass
class Plan:
    windows: list[Window]
    pit: dict[tuple[str, date], str]
    ltd: dict[str, date]
    unreachable: list[str]
    done: set[tuple[str, str, str]]
    # Raw request intervals already captured (including the legacy 31-day
    # windows), used to skip year-long windows whose range is fully covered.
    done_intervals: dict[str, list[tuple[date, date]]]


def _json(value: Any) -> Any:
    if isinstance(value, str):
        return json.loads(value)
    return value


def load_classification(path: Path) -> dict[str, tuple[str, str | None, str]]:
    """Read the single authoritative classification list; do not duplicate it here."""
    result: dict[str, tuple[str, str | None, str]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not DOC_ROW.match(line):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 6 or cells[5] not in {"A", "B", "C"}:
            continue
        symbol, _name, _delist, reason, subtype, evidence = cells[:6]
        result[symbol] = (
            REASON_LABELS.get(reason, "forced_delisting"),
            subtype if subtype and subtype != "—" else None,
            evidence,
        )
    return result


def _read_only(path: Path):
    return duckdb.connect(str(path), read_only=True)


def request_for(window: Window) -> dict:
    """Build the year-long `daily` request without the probe's 31-day cap."""
    return {
        "api_name": "daily",
        "params": {
            "ts_code": window.symbol,
            "start_date": window.start.strftime("%Y%m%d"),
            "end_date": window.end.strftime("%Y%m%d"),
        },
        "fields": FIELDS["daily"],
    }


def fully_covered(window: Window, intervals: dict[str, list[tuple[date, date]]]) -> bool:
    """True when previously captured raw intervals cover the whole window."""
    cursor = window.start
    for start, end in sorted(intervals.get(window.symbol, [])):
        if end < cursor:
            continue
        if start > cursor:
            return False
        cursor = max(cursor, end + timedelta(days=1))
        if cursor > window.end:
            return True
    return cursor > window.end


def load_plan(path: Path) -> Plan:
    classification = load_classification(CLASSIFICATION_DOC)
    with _read_only(path) as con:
        securities = con.execute(
            """SELECT symbol, list_date, delist_date FROM market.security
               WHERE delist_date BETWEEN ? AND ? ORDER BY symbol""",
            [WINDOW_START, WINDOW_END],
        ).fetchall()
        ltd_rows = con.execute(
            """WITH d AS (
                   SELECT symbol, delist_date FROM market.security
                   WHERE delist_date BETWEEN ? AND ?
               ), ev AS (
                   SELECT DISTINCT symbol, trade_date, status
                   FROM market.security_status_event
                   WHERE trade_date BETWEEN ? AND ?
               )
               SELECT d.symbol, max(e.trade_date) FROM d
               LEFT JOIN ev e ON e.symbol=d.symbol AND e.trade_date < d.delist_date
                    AND e.status IN ('normal','st')
               GROUP BY 1 ORDER BY 1""",
            [WINDOW_START, WINDOW_END, WINDOW_START, WINDOW_END],
        ).fetchall()
        pit_rows = con.execute(
            """SELECT DISTINCT symbol, trade_date, status FROM market.security_status_event
               WHERE trade_date BETWEEN ? AND ?
                 AND symbol IN (
                     SELECT symbol FROM market.security
                     WHERE delist_date BETWEEN ? AND ?
                 )""",
            [WINDOW_START, WINDOW_END, WINDOW_START, WINDOW_END],
        ).fetchall()
        snapshots = con.execute(
            """SELECT s.raw_payload FROM raw.vendor_snapshot s
               JOIN raw.import_batch b ON b.id=s.batch_id
               WHERE s.dataset=? AND b.status='success'""",
            [DATASET],
        ).fetchall()

    ltd = {symbol: day for symbol, day in ltd_rows if day is not None}
    pit: dict[tuple[str, date], str] = {}
    for symbol, day, status in pit_rows:
        key = (symbol, day)
        if key in pit and pit[key] != status:
            raise ValueError(f"conflicting PIT status for {symbol} on {day}")
        pit[key] = status
    done: set[tuple[str, str, str]] = set()
    done_intervals: dict[str, list[tuple[date, date]]] = {}
    for (payload,) in snapshots:
        request = _json(payload)["request"]
        params = request["params"]
        done.add((params["ts_code"], params["start_date"], params["end_date"]))
        done_intervals.setdefault(params["ts_code"], []).append(
            (
                datetime.strptime(params["start_date"], "%Y%m%d").date(),
                datetime.strptime(params["end_date"], "%Y%m%d").date(),
            )
        )
    windows: list[Window] = []
    unreachable = []
    for symbol, list_date, _delist in securities:
        if symbol not in classification:
            raise ValueError(f"missing classification for {symbol}")
        reason, subtype, evidence = classification[symbol]
        last = ltd.get(symbol)
        if last is None:
            unreachable.append(symbol)
            continue
        cursor = max(list_date or WINDOW_START, WINDOW_START)
        while cursor <= last:
            end = min(cursor + timedelta(days=WINDOW_DAYS - 1), last)
            windows.append(
                Window(symbol, cursor, end, last, reason, subtype, evidence)
            )
            cursor = end + timedelta(days=1)
    if len(classification) != len(securities):
        raise ValueError("classification list does not match the 95-symbol scope")
    return Plan(windows, pit, ltd, unreachable, done, done_intervals)


@contextmanager
def _session(path: Path, *, read_only: bool):
    engine = create_engine(
        f"duckdb:///{path.as_posix()}", connect_args={"read_only": read_only}
    )
    try:
        with Session(engine) as db:
            yield db
    finally:
        engine.dispose()


def _row_values(row: dict) -> dict[str, str]:
    return {key: str(value) for key, value in sorted(row.items())}


def publish_window(db: Session, window: Window, cap: dict, pit: dict) -> dict:
    request = cap["payload"]["request"]
    response = cap["payload"]["response"]
    rows = [] if cap["error"] else records(request, response, max_rows=MAX_ROWS_PER_WINDOW)
    params = {
        **request,
        "observed_at_utc": cap["observed"].isoformat(),
        "response_sha256": cap["digest"],
        "publication_scope": "raw_only",
        "pit_verified": False,
        # Tushare `daily` returns unadjusted prices; declaring the source
        # adjustment prevents a double-adjusted series being labelled 'none'.
        "source_adjust_flag": "none",
        "delist_reason": window.reason,
        "delist_subtype": window.subtype,
        "evidence_level": window.evidence,
        "source_ref": SOURCE_REF,
        "window_start": window.start.isoformat(),
        "window_end": window.end.isoformat(),
        "ltd_proxy": window.ltd.isoformat(),
    }
    repo = RawDailyBarImportRepository()
    reused = db.scalar(
        select(RawVendorSnapshot.id)
        .join(ImportBatch, ImportBatch.id == RawVendorSnapshot.batch_id)
        .where(
            RawVendorSnapshot.dataset == DATASET,
            RawVendorSnapshot.snapshot_date == window.end,
            RawVendorSnapshot.row_hash == cap["digest"],
            ImportBatch.status == "success",
        )
    )
    if reused is not None:
        return {"rows": 0, "published": 0, "skipped": {}, "error": None, "snapshot": "reused"}
    batch = repo.create_batch(
        db,
        batch_no=f"delist_daily_{uuid4().hex}",
        source_name=SOURCE,
        source_type="api",
        dataset=DATASET,
        request_params=params,
    )
    db.add(
        RawVendorSnapshot(
            batch_id=batch.id,
            source_name=SOURCE,
            dataset=DATASET,
            snapshot_date=window.end,
            raw_payload=cap["payload"],
            row_hash=cap["digest"],
        )
    )
    existing = dict(
        db.execute(
            select(RawDailyBar.trade_date, RawDailyBar.id)
            .join(ImportBatch, ImportBatch.id == RawDailyBar.batch_id)
            .where(
                ImportBatch.dataset == DATASET,
                RawDailyBar.symbol == window.symbol,
                RawDailyBar.adjust_type == "none",
                RawDailyBar.trade_date.between(window.start, window.end),
            )
        ).all()
    )
    market_repo = DailyBarRepository()
    skipped: Counter[str] = Counter()
    published = 0
    for row in rows:
        day = date.fromisoformat(row["trade_date"])
        if day > window.ltd:
            raise ValueError(f"LTD upper bound violated: {window.symbol} {day}")
        status = pit.get((window.symbol, day))
        if status not in {"normal", "st"}:
            skipped[status or "pit_missing"] += 1
            continue
        (op, high, low, close), shares, amount, pre_close = _trade(row, lots=True)
        if day in existing:
            raw_bar = db.get(RawDailyBar, existing[day])
        else:
            raw_bar = RawDailyBar(
                batch_id=batch.id,
                source_name=SOURCE,
                source_type="api",
                source_priority=50,
                symbol=window.symbol,
                raw_symbol=window.symbol,
                security_type="stock",
                trade_date=day,
                adjust_type="none",
                open=op,
                high=high,
                low=low,
                close=close,
                pre_close=pre_close,
                volume=shares,
                amount=amount,
                limit_up=None,
                limit_down=None,
                is_suspended=False,
                special_treatment_status="st" if status == "st" else "normal",
                row_hash=digest(_row_values(row)),
            )
            db.add(raw_bar)
            db.flush()
        market_repo.upsert_from_raw(
            db,
            raw_bar=raw_bar,
            quality_score=Decimal("100.00"),
            quality_status="trusted",
            is_suspect=False,
            source_count=1,
        )
        published += 1
    repo.finish_batch(
        db,
        batch,
        status="failed" if cap["error"] else "success",
        row_count=len(rows),
        accepted_count=published,
        rejected_count=len(rows) - published,
        error_message=cap["error"],
    )
    db.flush()
    return {
        "rows": len(rows),
        "published": published,
        "skipped": dict(skipped),
        "error": cap["error"],
        "snapshot": cap["digest"][:12],
    }


def collect(path: Path, plan: Plan, args: argparse.Namespace) -> int:
    lock = path.parent / "duckdb_write.lock"
    covered = {w.key: fully_covered(w, plan.done_intervals) for w in plan.windows}
    todo = [w for w in plan.windows if w.key not in plan.done and not covered[w.key]]
    if args.symbol:
        todo = [w for w in todo if w.symbol == args.symbol]
    if args.limit:
        todo = todo[: args.limit]
    print(
        json.dumps(
            {
                "mode": "collect",
                "total_windows": len(plan.windows),
                "already_done": sum(w.key in plan.done or covered[w.key] for w in plan.windows),
                "todo": len(todo),
                "unreachable_symbols": plan.unreachable,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    stats: Counter[str] = Counter()
    started = datetime.now(UTC)
    for index, window in enumerate(todo):
        if index and args.sleep:
            sleep(args.sleep)
        request = request_for(window)
        cap = capture(settings.tushare_token, request, max_rows=MAX_ROWS_PER_WINDOW)
        outcome = None
        for attempt in range(args.retries + 1):
            try:
                with duckdb_write_lock(lock, timeout_seconds=args.lock_timeout):
                    with _session(path, read_only=False) as db, db.begin():
                        outcome = publish_window(db, window, cap, plan.pit)
                break
            except DuckDbWriteLockTimeout:
                stats["lock_retry"] += 1
                if attempt >= args.retries:
                    stats["lock_failed"] += 1
                else:
                    sleep(2 * (attempt + 1))
        if outcome is None:
            continue
        stats["windows"] += 1
        stats["rows"] += outcome["rows"]
        stats["published"] += outcome["published"]
        stats[outcome["error"] or "ok"] += 1
        for reason, count in outcome["skipped"].items():
            stats[f"skip_{reason}"] += count
        if (index + 1) % 50 == 0 or index + 1 == len(todo):
            print(
                json.dumps(
                    {
                        "progress": index + 1,
                        "of": len(todo),
                        "elapsed_s": round((datetime.now(UTC) - started).total_seconds()),
                        **stats,
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
    print(json.dumps({"summary": dict(stats)}, ensure_ascii=False), flush=True)
    return int(stats["lock_failed"] > 0 or stats["provider_rejected"] > 0)


def verify(path: Path, plan: Plan, *, release_tag: str | None) -> int:
    symbols = {w.symbol for w in plan.windows}
    with _read_only(path) as con:
        rows = con.execute(
            """SELECT symbol, count(*), max(trade_date), count(pre_close),
                      count(limit_up), count(limit_down),
                      count(*) FILTER (WHERE is_suspended),
                      count(*) FILTER (WHERE special_treatment_status='st'),
                      string_agg(DISTINCT source_name, ',')
               FROM market.daily_bar
               WHERE symbol IN (SELECT unnest(?)) AND adjust_type='none'
               GROUP BY 1 ORDER BY 1""",
            [sorted(symbols)],
        ).fetchall()
        raw_count = con.execute(
            """SELECT count(*) FROM raw.daily_bar r JOIN raw.import_batch b
               ON b.id=r.batch_id WHERE b.dataset=?""",
            [DATASET],
        ).fetchone()[0]
        batches = con.execute(
            """SELECT status, count(*), sum(row_count), sum(accepted_count)
               FROM raw.import_batch WHERE dataset=? GROUP BY 1 ORDER BY 1""",
            [DATASET],
        ).fetchall()
        snapshots = con.execute(
            """SELECT count(*), count(DISTINCT row_hash) FROM raw.vendor_snapshot
               WHERE dataset=?""",
            [DATASET],
        ).fetchone()
    covered = sum(1 for row in rows if row[1] > 0)
    denominator = len(symbols) + len(plan.unreachable)
    upper_ok = all(
        row[2] <= plan.ltd[row[0]] for row in rows if row[0] in plan.ltd
    )
    warm = None
    if release_tag:
        warm_path = (
            path.parent / "warm" / "exported" / release_tag / "market" / "daily_bar"
        )
        parquet = f"{warm_path.as_posix()}/**/*.parquet"
        warm = duckdb.connect().execute(
            """SELECT count(*), count(*) FILTER (WHERE symbol IN (SELECT unnest(?))),
                      max(trade_date) FILTER (WHERE symbol IN (SELECT unnest(?)))
               FROM read_parquet(?)""",
            [sorted(symbols), sorted(symbols), parquet],
        ).fetchone()
    report = {
        "scope": "in_window_only",
        "symbols_in_scope": len(symbols),
        "unreachable_symbols": plan.unreachable,
        "covered_symbols": covered,
        "denominator": denominator,
        "coverage_rate": round(covered / denominator, 6) if denominator else 0,
        "l0_threshold": 0.95,
        "l0_pass": covered / denominator >= 0.95 if denominator else False,
        "market_rows": sum(row[1] for row in rows),
        "raw_rows": raw_count,
        "pre_close_kept": all(row[3] == row[1] for row in rows),
        "limit_up_filled": sum(row[4] for row in rows),
        "limit_down_filled": sum(row[5] for row in rows),
        "suspended_rows": sum(row[6] for row in rows),
        "st_rows": sum(row[7] for row in rows),
        "sources": sorted({row[8] for row in rows}),
        "market_ltd_bound_ok": upper_ok,
        "batches": [{"status": s, "n": n, "rows": r, "accepted": a} for s, n, r, a in batches],
        "snapshots": {"n": snapshots[0], "distinct_hash": snapshots[1]},
        "warm_release": (
            {"tag": release_tag, "rows": warm[0], "backfill_rows": warm[1]} if warm else None
        ),
        "missing_limits_declaration": (
            "回补 bar 的 limit_up/limit_down 为 NULL；涨跌停边界由 pre_close 推导"
        ),
    }
    print(json.dumps(report, ensure_ascii=False, default=str), flush=True)
    return int(not (report["l0_pass"] and upper_ok and report["pre_close_kept"]))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect", action="store_true")
    parser.add_argument("--plan", action="store_true", help="read-only plan summary")
    parser.add_argument("--verify", action="store_true", help="read-only acceptance report")
    parser.add_argument("--symbol")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--sleep", type=float, default=1.25)
    parser.add_argument("--retries", type=int, default=2)
    parser.add_argument("--lock-timeout", type=float, default=60.0)
    parser.add_argument("--release-tag")
    args = parser.parse_args(argv)
    if sum(bool(x) for x in (args.collect, args.plan, args.verify)) != 1:
        parser.error("choose exactly one of --collect / --plan / --verify")
    path = Path(settings.metadata_db_path).resolve(strict=True)
    plan = load_plan(path)
    if args.plan:
        print(
            json.dumps(
                {
                    "symbols": len({w.symbol for w in plan.windows}),
                    "windows": len(plan.windows),
                    "already_done": sum(
                        w.key in plan.done or fully_covered(w, plan.done_intervals)
                        for w in plan.windows
                    ),
                    "unreachable": plan.unreachable,
                    "pit_snapshots": len(plan.pit),
                    "first": [w.key for w in plan.windows[:3]],
                    "last": [w.key for w in plan.windows[-3:]],
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        return 0
    if args.verify:
        return verify(path, plan, release_tag=args.release_tag)
    if args.release_tag:
        parser.error("--release-tag only applies to --verify")
    return collect(path, plan, args)


if __name__ == "__main__":
    raise SystemExit(main())
