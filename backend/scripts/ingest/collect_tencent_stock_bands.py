"""Capture vendor-reported main-board bands for an explicitly requested trading date."""

from __future__ import annotations

import argparse
import json
import re
from base64 import b64encode
from datetime import UTC, date, datetime, time
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from http.client import HTTPException, IncompleteRead
from pathlib import Path
from urllib.request import Request, urlopen
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.market.stock_board import StockBoard, stock_board
from app.models.raw import RawVendorSnapshot
from app.repositories.raw import RawDailyBarImportRepository
from app.repositories.raw.vendor_snapshot import RawVendorSnapshotRepository
from app.utils.duckdb_write_lock import duckdb_write_lock

SOURCE = "tencent"
DATASET = "stock_price_band_observation"
ENDPOINT = "https://qt.gtimg.cn/q="
SHANGHAI = ZoneInfo("Asia/Shanghai")
MAX_BYTES = 16_384
OPENING_AUCTION = time(9, 15)


def parse_bands(
    content: bytes, *, observed_at: datetime, trade_date: date, codes: dict[str, str],
) -> dict[str, dict[str, str | bool]]:
    """Keep the quote's own session identity even when a response is stale."""
    if observed_at.utcoffset() is None:
        raise ValueError("an aware capture timestamp is required")
    report = {symbol: {"status": "missing"} for symbol in codes.values()}
    seen = set()
    for code, line in re.findall(r'v_(\w+)="([^"]*)";', content.decode("gb18030")):
        if code not in codes:
            continue
        symbol = codes[code]
        if code in seen:
            report[symbol] = {"status": "duplicate"}
            continue
        seen.add(code)
        fields = line.split("~")
        try:
            if (
                len(fields) < 49
                or fields[2] != symbol[:6]
                or not re.fullmatch(r"[0-9]{14}", fields[30])
            ):
                raise ValueError("invalid identity")
            quote_at = datetime.strptime(fields[30], "%Y%m%d%H%M%S").replace(tzinfo=SHANGHAI)
            previous, upper, lower = (Decimal(fields[i]) for i in (4, 47, 48))
            if not (
                all(value.is_finite() for value in (previous, upper, lower))
                and 0 < lower < upper
                and lower <= previous <= upper
            ):
                raise ValueError("invalid band")
        except (ValueError, InvalidOperation):
            report[symbol] = {"status": "invalid_row"}
            continue
        if quote_at.date() != trade_date:
            status = "different_session"
        elif quote_at > observed_at:
            status = "future_vendor_timestamp"
        else:
            status = "same_session"
        before_auction = (
            status == "same_session"
            and quote_at <= observed_at < datetime.combine(trade_date, OPENING_AUCTION, SHANGHAI)
        )
        report[symbol] = {
            "status": status, "quote_at": quote_at.isoformat(), "name": fields[1],
            "pre_close": str(previous), "limit_up": str(upper), "limit_down": str(lower),
            "reported_volume_lots": fields[6],
            "observed_before_auction": before_auction,
        }
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trade-date", type=date.fromisoformat, required=True)
    parser.add_argument("--symbol", action="append", required=True)
    parser.add_argument("--require-before-auction", action="store_true")
    args = parser.parse_args(argv)
    symbols = sorted({symbol.upper() for symbol in args.symbol})
    if len(symbols) > 8 or any(
        stock_board(symbol) not in {StockBoard.SH_MAIN, StockBoard.SZ_MAIN}
        for symbol in symbols
    ):
        parser.error("submit one to eight Shanghai or Shenzhen main-board symbols")
    codes = {symbol[-2:].lower() + symbol[:6]: symbol for symbol in symbols}
    request = Request(ENDPOINT + ",".join(codes), headers={"Referer": "https://gu.qq.com/"})
    body = b""
    error = None
    try:
        with urlopen(request, timeout=12) as response:
            body = response.read(MAX_BYTES + 1)
        if len(body) > MAX_BYTES:
            error = "response exceeds byte limit; retained prefix only"
            body = body[:MAX_BYTES]
    except IncompleteRead as exc:
        body = exc.partial[:MAX_BYTES]
        error = "incomplete response; retained prefix only"
    except (OSError, HTTPException) as exc:
        error = type(exc).__name__
    observed_at = datetime.now(UTC)
    try:
        report = {} if error else parse_bands(
            body, observed_at=observed_at, trade_date=args.trade_date, codes=codes,
        )
    except UnicodeDecodeError:
        report, error = {}, "invalid response encoding"
    matching = sum(
        row["status"] == "same_session"
        and (not args.require_before_auction or row["observed_before_auction"])
        for row in report.values()
    )
    status = "success" if matching == len(symbols) else ("partial" if matching else "failed")
    if status != "success" and error is None:
        error = ("symbol, session or 09:15 cutoff mismatch" if args.require_before_auction
                 else "symbol or session mismatch")

    payload = {
        "symbols": symbols, "response_base64": b64encode(body).decode("ascii"),
        "body_sha256": sha256(body).hexdigest(),
    }
    digest = sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    path = Path(settings.metadata_db_path).resolve(strict=True)
    with duckdb_write_lock(path.parent / "duckdb_write.lock", timeout_seconds=20):
        engine = create_engine(f"duckdb:///{path.as_posix()}")
        try:
            with Session(engine) as db, db.begin():
                imports = RawDailyBarImportRepository()
                batch = imports.create_batch(
                    db, batch_no=f"tencent_stock_bands_{uuid4().hex}", source_name=SOURCE,
                    source_type="api", dataset=DATASET,
                    request_params={"symbols": symbols, "endpoint": ENDPOINT,
                                    "trade_date": str(args.trade_date),
                                    "observed_at_utc": observed_at.isoformat(),
                                    "require_before_auction": args.require_before_auction,
                                    "scope": "raw_evidence", "pit_verified": False},
                )
                snapshot = RawVendorSnapshotRepository().add_if_changed(db, RawVendorSnapshot(
                    batch_id=batch.id, source_name=SOURCE, dataset=DATASET,
                    snapshot_date=args.trade_date, raw_payload=payload, row_hash=digest,
                ))
                batch.request_params = {
                    **batch.request_params, "snapshot_id": snapshot.snapshot_id,
                    "source_batch_id": snapshot.batch_id, "unchanged": not snapshot.inserted,
                }
                imports.finish_batch(
                    db, batch, status=status, row_count=len(symbols), accepted_count=matching,
                    rejected_count=len(symbols) - matching,
                    error_message=error,
                )
                batch_id = batch.id
        finally:
            engine.dispose()
    print(json.dumps({
        "batch_id": batch_id, "snapshot_id": snapshot.snapshot_id, "status": status,
        "body_sha256": payload["body_sha256"], "observed_at": observed_at.isoformat(),
        "quotes": report, "error": error,
    }, ensure_ascii=False, indent=2))
    return 0 if status == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
