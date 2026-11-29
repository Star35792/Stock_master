"""Record a real pre-auction read and evaluate the fixed 10/20-day forward cohort."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import duckdb
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.market.stock_board import stock_board
from app.models.raw import RawVendorSnapshot
from app.repositories.raw import RawDailyBarImportRepository
from app.utils.duckdb_write_lock import duckdb_write_lock
from scripts.research.challenge_conditional_fill_paths import INITIAL_CASH
from scripts.research.challenge_stock_signal_lookback_pair import (
    BASELINE,
    CHALLENGER,
    HORIZONS,
    WindowPair,
    _candidate_raw_digest,
    _completed_batches,
    evaluate_frozen_groups,
    freeze_pair,
    one_lot_budget_report,
)
from scripts.research.challenge_stock_single_slot_entry import (
    BUDGET_WITHIN_TOP_FOUR,
    SLOT_TENURES,
    evaluate_slot_paths,
    slot_labels_ready,
)
from scripts.research.freeze_stock_condition_candidates import (
    BOARD,
    CENT,
    LOOKBACK,
    PICKS,
    SHANGHAI,
)

WARMUP_START = date(2026, 11, 30)
FIRST_TARGET = date(2026, 12, 29)
SLOT_COUNT = 4
REFERENCE_DAYS = max(HORIZONS)
DATASET = "stock_lookback_pair_read_witness"
SOURCE = "local_database_read"
VERSION = 1
MAX_WITNESS_BYTES = 16_384
OPTIONS = {"threads": 2, "memory_limit": "1200MB", "temp_directory": ""}


@dataclass(frozen=True)
class Slot:
    number: int
    inputs: tuple[date, ...]
    reference: tuple[date, ...]

    @property
    def execution(self) -> date | None:
        return self.reference[0] if self.reference else None


def _canonical(payload: dict) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _batch_no(number: int) -> str:
    return f"{DATASET}-v{VERSION}-{number}"


def _cutoff(day: date) -> datetime:
    return datetime.combine(day, time(9, 15), SHANGHAI)


def _slots(db: duckdb.DuckDBPyConnection) -> tuple[Slot, ...]:
    rows = db.execute("""
        SELECT exchange, trade_date FROM market.trading_calendar
        WHERE exchange IN ('SH','SZ') AND is_open AND trade_date>=?
        QUALIFY row_number() OVER (PARTITION BY exchange ORDER BY trade_date)<=?
        ORDER BY trade_date
    """, [WARMUP_START, LOOKBACK + SLOT_COUNT * REFERENCE_DAYS]).fetchall()
    sh = tuple(day for exchange, day in rows if exchange == "SH")
    sz = tuple(day for exchange, day in rows if exchange == "SZ")
    common_length = min(len(sh), len(sz))
    shared = sh[:common_length]
    if (shared != sz[:common_length] or len(set(shared)) != len(shared)
            or (shared and shared[0] != WARMUP_START)
            or (common_length > LOOKBACK and shared[LOOKBACK] != FIRST_TARGET)
            or (common_length <= LOOKBACK and shared and shared[-1] >= FIRST_TARGET)):
        raise ValueError("Shanghai/Shenzhen calendar conflicts with the forward cohort")
    return tuple(
        Slot(number, shared[offset - LOOKBACK:offset], shared[offset:offset + REFERENCE_DAYS])
        for number, offset in enumerate(
            range(LOOKBACK, LOOKBACK + SLOT_COUNT * REFERENCE_DAYS, REFERENCE_DAYS), start=1,
        )
    )


def _payload(slot: Slot, frozen: WindowPair, start: datetime, end: datetime) -> dict:
    evidence = frozen.batch_evidence
    if evidence is None or slot.execution is None:
        raise ValueError("capture lacks a scheduled session or completed batch evidence")
    return {
        "version": VERSION, "slot": slot.number, "execution": slot.execution.isoformat(),
        "inputs": [day.isoformat() for day in frozen.sessions],
        "reference": [day.isoformat() for day in slot.reference],
        "read_started_at": start.isoformat(), "read_completed_at": end.isoformat(),
        "shared_pool": frozen.shared_pool, "shared_price_sha256": frozen.shared_price_sha256,
        "batch_count": evidence.count, "batch_sha256": evidence.sha256,
        "candidate_raw_sha256": evidence.candidate_sha256,
        "candidate_raw_ids": {symbol: list(ids)
                              for symbol, ids in evidence.candidate_raw_ids.items()},
        "candidates": {
            str(n): [[s.symbol, str(s.technical_limit)] for s in group]
            for n, group in frozen.candidates.items()
        },
    }


def _validate(payload: dict, slot: Slot) -> dict[int, tuple[tuple[str, Decimal], ...]]:
    reference = payload["reference"]
    if (slot.execution is None or len(slot.inputs) != LOOKBACK
            or payload["version"] != VERSION or payload["slot"] != slot.number
            or payload["execution"] != slot.execution.isoformat()
            or payload["inputs"] != [day.isoformat() for day in slot.inputs]
            or not reference or reference != [day.isoformat()
                                               for day in slot.reference[:len(reference)]]
            or len(_canonical(payload)) > MAX_WITNESS_BYTES):
        raise ValueError("cohort slot, calendar or payload size mismatch")
    start = datetime.fromisoformat(payload["read_started_at"])
    end = datetime.fromisoformat(payload["read_completed_at"])
    close = datetime.combine(slot.inputs[-1], time(15, 30), SHANGHAI)
    if (start.utcoffset() is None or end.utcoffset() is None
            or not close < start <= end < _cutoff(slot.execution)):
        raise ValueError("invalid preopen read clocks")
    if type(payload["shared_pool"]) is not int or payload["shared_pool"] < PICKS:
        raise ValueError("invalid common pool size")
    if type(payload["batch_count"]) is not int or payload["batch_count"] < 1:
        raise ValueError("invalid batch count")
    for name in ("shared_price_sha256", "batch_sha256", "candidate_raw_sha256"):
        if len(bytes.fromhex(payload[name])) != sha256().digest_size or len(payload[name]) != 64:
            raise ValueError("invalid input digest")
    if set(payload["candidates"]) != {str(BASELINE), str(CHALLENGER)}:
        raise ValueError("invalid lookback arms")
    keys = {int(n): tuple((s, Decimal(limit)) for s, limit in rows)
            for n, rows in payload["candidates"].items()}
    limits = {}
    for group in keys.values():
        if len(group) != PICKS or len({s for s, _ in group}) != PICKS:
            raise ValueError("invalid frozen seats")
        for symbol, limit in group:
            if (stock_board(symbol) not in BOARD or not limit.is_finite() or limit <= 0
                    or limit != limit.quantize(CENT) or limits.get(symbol, limit) != limit):
                raise ValueError("invalid frozen symbol or limit")
            limits[symbol] = limit
    raw_links = payload["candidate_raw_ids"]
    if len(limits) > payload["shared_pool"] or set(raw_links) != set(limits) or any(
        len(rows) != LOOKBACK or len(set(rows)) != LOOKBACK
        or any(type(identifier) is not int or identifier <= 0 for identifier in rows)
        for rows in raw_links.values()
    ):
        raise ValueError("invalid frozen raw links")
    return keys


def _verify_sources(db: duckdb.DuckDBPyConnection, slot: Slot, payload: dict) -> None:
    links = {(identifier, symbol, day) for symbol, rows in payload["candidate_raw_ids"].items()
             for identifier, day in zip(rows, slot.inputs, strict=True)}
    identifiers = {identifier for identifier, _, _ in links}
    rows = db.execute("""
        SELECT id, symbol, trade_date, open, high, low, close, volume, amount,
               imported_at, source_name
        FROM raw.daily_bar WHERE id IN (SELECT unnest(?))
    """, [sorted(identifiers)]).fetchall()
    start = datetime.fromisoformat(payload["read_started_at"])
    batches = _completed_batches(db, slot.inputs, start)
    if ({row[:3] for row in rows} != links or not identifiers.issubset(batches)
            or _candidate_raw_digest([(*row, *batches[row[0]]) for row in rows])
            != payload["candidate_raw_sha256"]):
        raise ValueError("frozen candidate raw or batch link is no longer verifiable")


def _witnesses(db: duckdb.DuckDBPyConnection, slots: tuple[Slot, ...], as_of: datetime) -> dict:
    witnesses = {}
    rows = db.execute("""
        SELECT v.id, v.snapshot_date, v.raw_payload, v.row_hash,
               b.batch_no, b.started_at, b.finished_at, b.status,
               b.row_count, b.accepted_count, b.rejected_count,
               v.source_name, b.source_name, v.dataset, b.dataset
        FROM raw.import_batch b FULL OUTER JOIN raw.vendor_snapshot v ON b.id=v.batch_id
        WHERE (v.dataset=? OR b.dataset=?) AND (b.finished_at IS NULL OR b.finished_at<?)
    """, [DATASET, DATASET, as_of]).fetchall()
    by_number = {slot.number: slot for slot in slots}
    for row in rows:
        (identifier, execution, raw, digest, batch_no, started, finished, status,
         row_count, accepted, rejected, snap_source, batch_source, snap_data, batch_data) = row
        if (identifier is None or (snap_source, batch_source) != (SOURCE, SOURCE)
                or (snap_data, batch_data) != (DATASET, DATASET)
                or (status, row_count, accepted, rejected) != ("success", 1, 1, 0)
                or started is None or finished is None):
            raise ValueError("incomplete or mismatched forward witness")
        payload = json.loads(raw)
        number = payload["slot"]
        if (type(number) is not int or number not in by_number or number in witnesses
                or batch_no != _batch_no(number) or execution != by_number[number].execution
                or sha256(_canonical(payload)).hexdigest() != digest):
            raise ValueError("forward witness identity, calendar or hash mismatch")
        keys = _validate(payload, by_number[number])
        if not datetime.fromisoformat(payload["read_completed_at"]) <= started <= finished:
            raise ValueError("forward witness storage clock mismatch")
        _verify_sources(db, by_number[number], payload)
        witnesses[number] = (identifier, digest, payload, keys)
    return witnesses


def _open_read(path: Path) -> duckdb.DuckDBPyConnection:
    db = duckdb.connect(path, read_only=True, config=OPTIONS)
    try:
        db.execute("SET TimeZone='UTC'")
        db.execute("BEGIN TRANSACTION")
    except BaseException:
        db.close()
        raise
    return db


def _capture(path: Path, execution: date) -> dict | None:
    start = datetime.now(UTC)
    if start >= _cutoff(execution):
        raise ValueError("the preopen read cutoff has passed")
    with _open_read(path) as db:
        slot = next((slot for slot in _slots(db) if slot.execution == execution), None)
        if slot is None:
            raise ValueError("requested date is not a published cohort slot")
        frozen = freeze_pair(db, execution, start, require_completed_batches=True)
    end = datetime.now(UTC)
    if not start <= end < _cutoff(execution):
        raise ValueError("preopen read did not finish on time or the clock moved backwards")
    if not frozen.candidates:
        return None
    payload = _payload(slot, frozen, start, end)
    _validate(payload, slot)
    return payload


def _store(path: Path, payload: dict) -> None:
    number = payload["slot"]
    with duckdb_write_lock(path.parent / "duckdb_write.lock", timeout_seconds=10):
        with _open_read(path) as db:
            slots = _slots(db)
            slot = slots[number - 1]
            _validate(payload, slot)
            _verify_sources(db, slot, payload)
            if number in _witnesses(db, slots, datetime.now(UTC)):
                return
        engine = create_engine(f"duckdb:///{path.as_posix()}")
        try:
            with Session(engine) as db, db.begin():
                imports = RawDailyBarImportRepository()
                batch = imports.create_batch(
                    db, batch_no=_batch_no(number), source_name=SOURCE, source_type="manual",
                    dataset=DATASET,
                    request_params={"scope": "raw_evidence", "pit_verified": False},
                )
                if batch.started_at < datetime.fromisoformat(payload["read_completed_at"]):
                    raise ValueError("database clock moved behind the completed read")
                db.add(RawVendorSnapshot(
                    batch_id=batch.id, source_name=SOURCE, dataset=DATASET,
                    snapshot_date=slot.execution, raw_payload=payload,
                    row_hash=sha256(_canonical(payload)).hexdigest(),
                ))
                imports.finish_batch(db, batch, status="success", row_count=1,
                                     accepted_count=1, rejected_count=0)
        finally:
            engine.dispose()


def _slot_tenure_report(
    db: duckdb.DuckDBPyConnection, slot: Slot, as_of: datetime, budget: dict,
) -> dict:
    sessions = slot.reference[:SLOT_TENURES[-1]]
    report = {"reference_sessions": sessions, "status": "awaiting_reference_calendar"}
    if len(sessions) < SLOT_TENURES[-1]:
        return report
    if not slot_labels_ready(sessions, as_of):
        report["status"] = "awaiting_reference_close"
        return report

    groups = {
        n: {BUDGET_WITHIN_TOP_FOUR: tuple(
            (rank, seat["symbol"], seat["technical_limit"])
            for rank, seat in enumerate(group["candidates"], start=1) if seat["within_budget"]
        )}
        for n, group in budget["groups"].items()
    }
    report.update(status="reference_labels_checked", **evaluate_slot_paths(
        db, groups, sessions, as_of,
    ))
    return report


def _slot_tenure_summary(reports: list[dict]) -> dict:
    ready = [row["single_slot_tenure"]["groups"] for row in reports
             if row.get("single_slot_tenure", {}).get("status") == "reference_labels_checked"]
    baseline = SLOT_TENURES[-1]
    paired = {}
    for lookback in (BASELINE, CHALLENGER):
        paths = [groups[lookback][BUDGET_WITHIN_TOP_FOUR]["active_sessions"] for groups in ready]
        paired[lookback] = {}
        for tenure in SLOT_TENURES[:-1]:
            counts = Counter()
            for group in paths:
                challenger = group[tenure]["strict"]["status"]
                control = group[baseline]["strict"]["status"]
                if "unknown" not in (challenger, control):
                    counts[int(challenger == "price_touch") - int(control == "price_touch")] += 1
            paired[lookback][tenure] = {
                "additional_touch": counts[1], "lost_touch": counts[-1],
                "same_touch_status": counts[0], "unresolved": SLOT_COUNT - counts.total(),
            }
    return {
        "planned_slots": SLOT_COUNT, "checked_slots": len(ready),
        "baseline_sessions": baseline, "strict_paired_results": paired,
    }


def audit(db: duckdb.DuckDBPyConnection, as_of: datetime) -> dict:
    if as_of.utcoffset() is None:
        raise ValueError("an aware observation time is required")
    slots = _slots(db)
    witnesses = _witnesses(db, slots, as_of)
    reports = []
    for slot in slots:
        row = {"slot": slot.number, "execution": slot.execution, "input_sessions": slot.inputs,
               "reference_sessions": slot.reference, "status": "calendar_pending"}
        if slot.execution is not None:
            if slot.number in witnesses:
                identifier, digest, payload, keys = witnesses[slot.number]
                row.update(status="awaiting_reference_calendar", witness_id=identifier,
                           witness_sha256=digest, witness=payload)
                if len(slot.reference) == REFERENCE_DAYS:
                    row["status"] = "awaiting_reference_close"
                    if as_of > datetime.combine(slot.reference[-1], time(15, 30), SHANGHAI):
                        row.update(evaluate_frozen_groups(
                            db, keys, slot.reference, as_of, require_postclose_lineage=True,
                        ))
                        row["status"] = "reference_labels_checked"
                if row["status"] != "reference_labels_checked":
                    row["one_lot_budget"] = one_lot_budget_report(keys, slot.execution)
                row["single_slot_tenure"] = _slot_tenure_report(
                    db, slot, as_of, row["one_lot_budget"],
                )
            elif as_of < _cutoff(slot.execution):
                row["status"] = "awaiting_preopen_read"
            else:
                row["status"] = "missing_preopen_read"
        reports.append(row)
    return {
        "as_of": as_of, "planned_slots": SLOT_COUNT, "witnessed_slots": len(witnesses),
        "complete_price_pairs": {
            h: sum(row.get("challenger_minus_baseline", {}).get("price", {}).get(h) is not None
                   for row in reports)
            for h in HORIZONS
        },
        "single_slot_tenure": _slot_tenure_summary(reports),
        "execution_eligible": False, "cash": INITIAL_CASH, "approved_shares": 0,
        "orders": [], "fills": [], "holdings": [], "slots": reports,
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=settings.metadata_db_path)
    parser.add_argument("--record-read", type=date.fromisoformat, metavar="YYYY-MM-DD")
    args = parser.parse_args(argv)
    path = Path(args.database).resolve(strict=True)
    attempt = None
    with _open_read(path) as db:
        report = audit(db, datetime.now(UTC))
    if args.record_read:
        existing = any(row["execution"] == args.record_read and row.get("witness_id") is not None
                       for row in report["slots"])
        if not existing:
            payload = _capture(path, args.record_read)
            if payload is not None:
                _store(path, payload)
                with _open_read(path) as db:
                    report = audit(db, datetime.now(UTC))
            else:
                attempt = "insufficient_shared_pool"
    if attempt:
        report["capture_status"] = attempt
    print(json.dumps(report, default=str, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
