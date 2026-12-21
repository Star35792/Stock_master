"""Compare four bounded historical windows. Only --collect contacts Tushare or writes raw."""

import argparse
import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from time import sleep

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.data_sources.delist_probe import FIELDS, history_request
from app.services.delist_audit import BASELINE, audit_lists
from app.services.delist_probe import WINDOWS, capture, compare, persist
from app.utils.duckdb_write_lock import duckdb_write_lock


@contextmanager
def _session(path: Path, *, read_only: bool) -> Iterator[Session]:
    engine = create_engine(f"duckdb:///{path.as_posix()}", connect_args={"read_only": read_only})
    try:
        with Session(engine) as db:
            yield db
    finally:
        # Close the DuckDB file handle before releasing the writer lock or switching mode.
        engine.dispose()


def _collect(path: Path, args: argparse.Namespace) -> tuple[list[int], bool]:
    receipts = []
    failed = False
    try:
        for symbol, (start, end) in WINDOWS.items():
            if args.symbol and symbol != args.symbol:
                continue
            captures = []
            for endpoint in FIELDS:
                if args.endpoint and endpoint != args.endpoint:
                    continue
                if receipts or captures:
                    sleep(1.25)
                req = history_request(endpoint, symbol, start, end)
                captures.append(capture(settings.tushare_token, req))
            with duckdb_write_lock(path.parent / "duckdb_write.lock", timeout_seconds=10):
                with _session(path, read_only=False) as db, db.begin():
                    batch = persist(db, captures)
                receipts.extend(batch)
            failed |= any(item["error"] for item in captures)
    finally:
        # A later interrupted request or lock timeout must not hide committed batches.
        if receipts:
            print(json.dumps({"receipts": receipts}), flush=True)
    return receipts, failed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect", action="store_true")
    parser.add_argument("--endpoint", choices=FIELDS)
    parser.add_argument("--symbol", choices=WINDOWS)
    parser.add_argument("--audit-lists", action="store_true", help="verify raw list snapshots")
    parser.add_argument("--ids", nargs=3, type=int, metavar=("TUSHARE", "SH", "SZ"))
    parser.add_argument("--details", action="store_true")
    args = parser.parse_args()
    if args.audit_lists and args.collect:
        parser.error("--audit-lists is read-only")
    if (args.ids or args.details) and not args.audit_lists:
        parser.error("--ids and --details require --audit-lists")
    if not args.collect and (args.endpoint or args.symbol):
        parser.error("--endpoint and --symbol narrow --collect only")
    path = Path(settings.metadata_db_path).resolve(strict=True)
    receipts, failed = _collect(path, args) if args.collect else ([], False)
    with _session(path, read_only=True) as db:
        if args.audit_lists:
            result = audit_lists(db, tuple(args.ids or BASELINE), details=args.details)
            print(json.dumps(result, default=str, ensure_ascii=False))
            return 0
        report = compare(db, tuple(receipts))
    print(
        json.dumps(
            {"publication_scope": "raw_only", "pit_verified": False, "windows": report},
            default=str,
            ensure_ascii=False,
        )
    )
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
