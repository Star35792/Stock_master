"""Probe and optionally record actual reads for two frozen quote deadlines."""

from __future__ import annotations

import argparse
import json
from base64 import b64decode
from datetime import UTC, date, datetime, time
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import duckdb
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.models.raw import ImportBatch, RawVendorSnapshot
from app.repositories.raw import RawDailyBarImportRepository
from app.utils.duckdb_write_lock import duckdb_write_lock
from scripts.ingest.collect_tencent_stock_bands import (
    DATASET,
    OPENING_AUCTION,
    SHANGHAI,
    SOURCE,
    parse_bands,
)
from scripts.research.challenge_conditional_fill_paths import INITIAL_CASH

SYMBOL = "600015.SH"
LIMIT = Decimal("6.75")
QUANTITY = 100
FROZEN_SESSIONS = (date(2026, 11, 30), date(2026, 12, 1), date(2026, 12, 2))
CONTINUOUS = time(9, 30)
WITNESS_DATASET = "stock_band_read_witness"
WITNESS_SOURCE = "local_database_read"


def _observations(db: duckdb.DuckDBPyConnection, day: date, as_of: datetime) -> list[dict]:
    rows = db.execute("""
        SELECT v.id, c.id, v.raw_payload, v.row_hash,
            c.request_params->>'observed_at_utc', c.finished_at
        FROM raw.import_batch c JOIN raw.vendor_snapshot v
          ON v.id=TRY_CAST(c.request_params->>'snapshot_id' AS BIGINT)
         AND v.batch_id=TRY_CAST(c.request_params->>'source_batch_id' AS BIGINT)
         AND v.dataset=c.dataset AND v.source_name=c.source_name
        WHERE c.source_name=? AND c.dataset=? AND v.snapshot_date=?
          AND json_extract_string(c.request_params, '$.trade_date')=CAST(? AS VARCHAR)
          AND c.status IN ('success', 'partial') AND c.finished_at<?
        ORDER BY c.finished_at, c.id
    """, [SOURCE, DATASET, day, day, as_of]).fetchall()
    observed_quotes = []
    for snapshot, batch, raw, digest, received, finished in rows:
        if received is None:
            continue
        capture = datetime.fromisoformat(received)
        if capture.utcoffset() is None or not capture <= finished < as_of:
            continue
        payload = json.loads(raw)
        if sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest() != digest:
            raise ValueError(f"quote snapshot {snapshot} payload hash mismatch")
        if SYMBOL not in payload["symbols"]:
            continue
        content = b64decode(payload["response_base64"], validate=True)
        if sha256(content).hexdigest() != payload["body_sha256"]:
            raise ValueError(f"quote snapshot {snapshot} response hash mismatch")
        quote = parse_bands(
            content, observed_at=capture, trade_date=day, codes={"sh600015": SYMBOL},
        )[SYMBOL]
        if quote["status"] == "same_session":
            observed_quotes.append({
                **quote, "captured_at": capture, "batch_marker": finished,
                "snapshot_id": snapshot, "capture_batch_id": batch, "snapshot_sha256": digest,
            })
    return observed_quotes


def _witness_payload(
    quote: dict, deadline: datetime, started: datetime, completed: datetime,
) -> dict | None:
    if not quote["captured_at"] <= quote["batch_marker"] < started <= completed < deadline:
        return None
    return {
        "version": 1, "symbol": SYMBOL,
        "trade_date": deadline.astimezone(SHANGHAI).date().isoformat(),
        "cutoff_utc": deadline.astimezone(UTC).isoformat(),
        "read_started_at_utc": started.astimezone(UTC).isoformat(),
        "read_completed_at_utc": completed.astimezone(UTC).isoformat(),
        "snapshot_id": quote["snapshot_id"], "capture_batch_id": quote["capture_batch_id"],
        "snapshot_sha256": quote["snapshot_sha256"],
        "captured_at_utc": quote["captured_at"].astimezone(UTC).isoformat(),
        "capture_batch_marker_utc": quote["batch_marker"].astimezone(UTC).isoformat(),
    }


def _witness_batch_no(day: date, deadline: datetime) -> str:
    return f"stock-band-read-{SYMBOL}-{day:%Y%m%d}-{deadline.astimezone(SHANGHAI):%H%M}"


def _read_witnesses(
    db: duckdb.DuckDBPyConnection, day: date, as_of: datetime, observations: list[dict],
) -> dict[datetime, dict]:
    rows = db.execute("""
        SELECT w.id, w.raw_payload, w.row_hash, b.finished_at, b.batch_no
        FROM raw.vendor_snapshot w JOIN raw.import_batch b ON b.id=w.batch_id
        WHERE w.dataset=? AND w.source_name=? AND w.snapshot_date=?
          AND b.dataset=w.dataset AND b.source_name=w.source_name
          AND b.status='success' AND b.finished_at<?
    """, [WITNESS_DATASET, WITNESS_SOURCE, day, as_of]).fetchall()
    quotes = {(q["snapshot_id"], q["capture_batch_id"]): q for q in observations}
    deadlines = {datetime.combine(day, clock, SHANGHAI) for clock in (OPENING_AUCTION, CONTINUOUS)}
    result = {}
    for witness_id, raw, digest, finished, batch_no in rows:
        payload = json.loads(raw)
        if sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest() != digest:
            raise ValueError(f"read witness {witness_id} payload hash mismatch")
        deadline, started, completed = (
            datetime.fromisoformat(payload[key])
            for key in ("cutoff_utc", "read_started_at_utc", "read_completed_at_utc")
        )
        key = (payload["snapshot_id"], payload["capture_batch_id"])
        quote = quotes.get(key)
        if (deadline not in deadlines or deadline in result or quote is None
                or batch_no != _witness_batch_no(day, deadline)
                or started.utcoffset() is None or completed.utcoffset() is None
                or completed > finished
                or payload != _witness_payload(quote, deadline, started, completed)):
            raise ValueError(f"read witness {witness_id} identity, linkage or clock mismatch")
        result[deadline] = {"id": witness_id, "quote": quote, "read_completed_at": completed}
    return result


def audit(db: duckdb.DuckDBPyConnection, as_of: datetime) -> list[dict]:
    if as_of.utcoffset() is None:
        raise ValueError("an aware observation timestamp is required")
    report = []
    for day in FROZEN_SESSIONS:
        opened = db.execute("""
            SELECT is_open FROM market.trading_calendar WHERE exchange='SH' AND trade_date=?
        """, [day]).fetchone()
        observations = _observations(db, day, as_of) if opened == (True,) else []
        observed_reads = _read_witnesses(db, day, as_of, observations) if opened == (True,) else {}
        for clock in (OPENING_AUCTION, CONTINUOUS):
            deadline = datetime.combine(day, clock, SHANGHAI)
            visible = [quote for quote in observations if quote["batch_marker"] < deadline]
            bands = {
                tuple(Decimal(quote[key]) for key in ("pre_close", "limit_up", "limit_down"))
                for quote in visible
            }
            if opened != (True,):
                state = "交易日历未证实"
            elif len(bands) > 1:
                state = "截止前价带冲突"
            elif visible:
                state = "截止前实读已留证" if deadline in observed_reads else "账面时点符合"
            elif as_of < deadline:
                state = "截止时间未到"
            else:
                state = "缺截止前同日收据"
            witness = observed_reads.get(deadline) if len(bands) == 1 else None
            quote = witness["quote"] if witness else visible[0] if len(bands) == 1 else None
            report.append({
                "date": day, "deadline": deadline, "receipt_status": state, "quote": quote,
                "witness": witness,
                "limit_within_band": (
                    Decimal(quote["limit_down"]) <= LIMIT <= Decimal(quote["limit_up"])
                    if quote else None
                ),
                "trade_status_verified": False,
                "approved_shares": 0, "orders": 0, "fills": 0, "cash": INITIAL_CASH,
            })
    return report


def markdown(report: list[dict], *, read_completed_at: datetime) -> str:
    table = [
        "| 读取时间（北京时间） | 冻结证券 | 观察限价（元） | 情景手数（股） |",
        "| --- | --- | ---: | ---: |",
        f"| {read_completed_at.astimezone(SHANGHAI).isoformat(sep=' ')} |"
        f" {SYMBOL} | {LIMIT} | {QUANTITY} |",
        "",
        "| 日期 | 收据截止 | 价带证据 | 快照/批次 | 下限/上限 | 截止前实读 | 限价在价带内 |"
        " 实读凭证／时间（北京时间） | 交易状态 |"
        " 委托/成交 | 持仓 | 现金（元） |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | ---: |",
    ]
    for row in report:
        quote = row["quote"]
        receipt = f"{quote['snapshot_id']}/{quote['capture_batch_id']}" if quote else "—"
        band = f"{quote['limit_down']}/{quote['limit_up']}" if quote else "—"
        witness = row["witness"]
        read_in_this_run = quote is not None and read_completed_at < row["deadline"]
        read_before = witness is not None or read_in_this_run
        contemporaneous = "是" if read_before else "—"
        proof = "—"
        if witness:
            completed = witness["read_completed_at"].astimezone(SHANGHAI).isoformat(sep=" ")
            proof = f"{witness['id']}／{completed}"
        inside = {True: "是", False: "否", None: "—"}[row["limit_within_band"]]
        table.append(
            f"| {row['date']} | {row['deadline']:%H:%M} | {row['receipt_status']} |"
            f" {receipt} | {band} | {contemporaneous} | {inside} | {proof} |"
            f" 未获独立核证 | 0/0 | 空仓 | {row['cash']:.2f} |"
        )
    return "\n".join(table)


def _take_read(path: Path) -> tuple[list[dict], datetime, datetime]:
    started = datetime.now(UTC)
    with duckdb.connect(str(path), read_only=True) as db:
        db.execute("SET TimeZone='UTC'")
        db.execute("BEGIN TRANSACTION")
        result = audit(db, started)
    completed = datetime.now(UTC)
    if completed < started:
        raise ValueError("the local wall clock moved backwards during the read")
    return result, started, completed


def _write_witnesses(path: Path, records: list[tuple[date, datetime, dict]]) -> None:
    if not records:
        return
    with duckdb_write_lock(path.parent / "duckdb_write.lock", timeout_seconds=10):
        engine = create_engine(f"duckdb:///{path.as_posix()}")
        try:
            with Session(engine) as db, db.begin():
                imports = RawDailyBarImportRepository()
                for day, deadline, payload in records:
                    batch_no = _witness_batch_no(day, deadline)
                    if db.scalar(select(ImportBatch.id).where(ImportBatch.batch_no == batch_no)):
                        continue
                    batch = imports.create_batch(
                        db, batch_no=batch_no, source_name=WITNESS_SOURCE, source_type="manual",
                        dataset=WITNESS_DATASET, request_params={"scope": "raw_evidence",
                                                                "pit_verified": False},
                    )
                    digest = sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
                    db.add(RawVendorSnapshot(
                        batch_id=batch.id, source_name=WITNESS_SOURCE, dataset=WITNESS_DATASET,
                        snapshot_date=day, raw_payload=payload, row_hash=digest,
                    ))
                    imports.finish_batch(db, batch, status="success", row_count=1,
                                         accepted_count=1, rejected_count=0)
        finally:
            engine.dispose()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--record-read", action="store_true",
                        help="留存本次截止前已实际读到的凭证")
    args = parser.parse_args(argv)
    path = Path(settings.metadata_db_path).resolve(strict=True)
    result, started, completed = _take_read(path)
    if args.record_read:
        records = []
        for row in result:
            if row["quote"] and not row["witness"]:
                payload = _witness_payload(row["quote"], row["deadline"], started, completed)
                if payload is not None:
                    records.append((row["date"], row["deadline"], payload))
        if records:
            _write_witnesses(path, records)
            result, _, completed = _take_read(path)
    print(markdown(result, read_completed_at=completed))


if __name__ == "__main__":
    main()
