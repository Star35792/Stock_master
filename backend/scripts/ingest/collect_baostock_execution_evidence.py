"""Capture bounded BaoStock SDK responses as raw research evidence only."""

from __future__ import annotations

import argparse
import json
import re
import socket
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from importlib import import_module
from pathlib import Path
from uuid import uuid4

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.models.raw import RawVendorSnapshot
from app.repositories.raw import RawDailyBarImportRepository
from app.utils.duckdb_write_lock import duckdb_write_lock

SOURCE = "baostock"
DATASET = "stock_execution_evidence"
DAILY_FIELDS = "date,code,open,high,low,close,preclose,volume,amount,adjustflag,tradestatus,isST"
MINUTE_FIELDS = "date,time,code,open,high,low,close,volume,amount,adjustflag"


@dataclass(frozen=True)
class Request:
    symbol: str
    start: date
    end: date
    frequency: str

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[0-9]{6}\.(SH|SZ)", self.symbol):
            raise ValueError("expected a normalized Shanghai or Shenzhen security code")
        days = (self.end - self.start).days
        if self.frequency not in ("d", "5") or not 0 <= days <= 30:
            raise ValueError("request must cover at most 31 calendar days")
        if self.frequency == "5" and days:
            raise ValueError("minute evidence is limited to one session per request")

    @property
    def vendor_code(self) -> str:
        code, exchange = self.symbol.split(".")
        return f"{exchange.lower()}.{code}"

    @property
    def fields(self) -> str:
        return DAILY_FIELDS if self.frequency == "d" else MINUTE_FIELDS

    def parameters(self) -> dict:
        return {"symbol": self.symbol, "code": self.vendor_code, "start_date": str(self.start),
                "end_date": str(self.end), "frequency": self.frequency, "adjustflag": "3",
                "fields": self.fields, "endpoint": "query_history_k_data_plus"}


@dataclass(frozen=True)
class SessionRequest(Request):
    """Require the exact exchange sessions, without changing the provider's wire format."""

    sessions: tuple[date, ...]

    def __post_init__(self):
        super().__post_init__()
        if (
            self.frequency != "d" or not self.sessions
            or any(type(d) is not date for d in self.sessions)
            or self.sessions != tuple(sorted(set(self.sessions)))
            or self.sessions[0] != self.start or self.sessions[-1] != self.end
        ):
            raise ValueError("invalid expected evidence sessions")


@dataclass(frozen=True)
class Capture:
    request: Request
    observed_at: datetime
    fields: list[str]
    rows: list[list[str]]
    error_code: str
    error_message: str

    def payload(self) -> dict:
        return {"request": self.request.parameters(), "fields": self.fields, "rows": self.rows,
                "error_code": self.error_code, "error_message": self.error_message}


def fetch(sdk, request: Request) -> Capture:
    rows = []
    fields = []
    error_code, error_message = "0", ""
    try:
        cursor = sdk.query_history_k_data_plus(
            request.vendor_code, request.fields, start_date=str(request.start),
            end_date=str(request.end), frequency=request.frequency, adjustflag="3",
        )
        fields = list(cursor.fields or [])
        while cursor.error_code == "0" and cursor.next():
            if len(rows) >= 64:
                raise ValueError("bounded response limit reached; retained prefix only")
            rows.append(cursor.get_row_data())
        error_code = str(cursor.error_code)
        if error_code != "0":
            error_message = (cursor.error_msg or "")[:300]
    except Exception as exc:  # Preserve any received prefix on SDK or network errors.
        error_code, error_message = "local_error", type(exc).__name__
    return Capture(request, datetime.now(UTC), fields, rows, error_code, error_message)


def session_values(row):
    """Keep real cross-source disagreements, but reject data the daily auditor cannot parse."""
    if not all(isinstance(v, str) for v in row.values()):
        return False
    if row["tradestatus"] not in {"0", "1"} or row["isST"] not in {"0", "1"}:
        return False
    if row["tradestatus"] == "0":
        return True  # A suspension is a status discrepancy, not a price observation.
    try:
        prices = {k: Decimal(row[k]) for k in (
            "open", "high", "low", "close", "preclose", "volume", "amount",
        )}
    except InvalidOperation:
        return False
    return (
        all(x.is_finite() and x > 0 for x in prices.values())
        and prices["low"] <= min(prices["open"], prices["close"])
        and max(prices["open"], prices["close"]) <= prices["high"]
    )


def _usable(capture: Capture) -> bool:
    request = capture.request
    if capture.error_code != "0" or not capture.rows or capture.fields != request.fields.split(","):
        return False
    identities = set()
    for values in capture.rows:
        if not isinstance(values, (list, tuple)) or len(values) != len(capture.fields):
            return False
        row = dict(zip(capture.fields, values, strict=True))
        if isinstance(request, SessionRequest) and not session_values(row):
            return False
        try:
            day = date.fromisoformat(row["date"])
        except (ValueError, TypeError):
            return False
        key = (day, row.get("time"))
        if (key in identities or row["code"] != request.vendor_code or row["adjustflag"] != "3"
            or not request.start <= day <= request.end):
            return False
        if request.frequency == "5" and not re.fullmatch(r"\d{17}", row["time"]):
            return False
        if request.frequency == "5" and row["time"][:8] != day.strftime("%Y%m%d"):
            return False
        identities.add(key)
    if isinstance(request, SessionRequest):
        return [row[0] for row in capture.rows] == list(map(str, request.sessions))
    return True


def store(db: Session, capture: Capture) -> dict:
    payload = capture.payload()
    content = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if len(content.encode()) > 64_000:
        raise ValueError("source evidence exceeds the per-request storage limit")
    digest = sha256(content.encode()).hexdigest()
    snapshot_day = capture.request.end
    existing = db.scalar(select(RawVendorSnapshot).where(
        RawVendorSnapshot.source_name == SOURCE, RawVendorSnapshot.dataset == DATASET,
        RawVendorSnapshot.snapshot_date == snapshot_day, RawVendorSnapshot.row_hash == digest,
    ).order_by(RawVendorSnapshot.id).limit(1))
    if existing is not None:
        return {"snapshot_id": existing.id, "batch_id": existing.batch_id,
                "rows": len(capture.rows),
                "sha256": digest, "unchanged": True, "valid_response": _usable(capture)}

    repository = RawDailyBarImportRepository()
    batch = repository.create_batch(
        db, batch_no=f"baostock_execution_{uuid4().hex}", source_name=SOURCE, source_type="api",
        dataset=DATASET, request_params={**capture.request.parameters(),
            "observed_at_utc": capture.observed_at.isoformat(), "response_sha256": digest,
            "research_scope": "raw_only", "pit_verified": False},
    )
    snapshot = RawVendorSnapshot(batch_id=batch.id, source_name=SOURCE, dataset=DATASET,
                                 snapshot_date=snapshot_day, raw_payload=payload, row_hash=digest)
    db.add(snapshot)
    good = _usable(capture)
    count = len(capture.rows)
    error = None if good else f"provider response unavailable or invalid: {capture.error_code}"
    if not good and capture.error_code == "0" and isinstance(capture.request, SessionRequest):
        error = "invalid provider response or incomplete exchange sessions"
    repository.finish_batch(
        db, batch, status="success" if good else "failed", row_count=count,
        accepted_count=count if good else 0, rejected_count=0 if good else count,
        error_message=error,
    )
    db.flush()
    return {"snapshot_id": snapshot.id, "batch_id": batch.id, "rows": count, "sha256": digest,
            "unchanged": False, "valid_response": good}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", action="append", required=True)
    parser.add_argument("--start-date", type=date.fromisoformat, required=True)
    parser.add_argument("--end-date", type=date.fromisoformat, required=True)
    parser.add_argument("--frequency", choices=("d", "5"), default="d")
    args = parser.parse_args()
    symbols = tuple(dict.fromkeys(symbol.upper() for symbol in args.symbol))
    if len(symbols) > 8:
        parser.error("a probe is capped at eight symbols")
    requests = [Request(symbol, args.start_date, args.end_date, args.frequency)
                for symbol in symbols]
    sdk = import_module("baostock")
    old_timeout = socket.getdefaulttimeout()
    socket.setdefaulttimeout(8)
    try:
        login = sdk.login()
        if login.error_code != "0":
            captures = [Capture(p, datetime.now(UTC), [], [], str(login.error_code), "login failed")
                        for p in requests]
        else:
            try:
                captures = [fetch(sdk, request) for request in requests]
            finally:
                sdk.logout()
    finally:
        socket.setdefaulttimeout(old_timeout)

    path = Path(settings.metadata_db_path).resolve(strict=True)
    with duckdb_write_lock(path.parent / "duckdb_write.lock", timeout_seconds=10):
        engine = create_engine(f"duckdb:///{path.as_posix()}")
        try:
            with Session(engine) as db, db.begin():
                result = {capture.request.symbol: store(db, capture) for capture in captures}
        finally:
            engine.dispose()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not all(row["valid_response"] for row in result.values()):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
