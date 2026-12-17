"""Audit how much independent signal-day status evidence the CV20 shortlist needs."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from pathlib import Path
from typing import Any

import duckdb

from scripts.ingest.collect_baostock_execution_evidence import (
    DATASET,
    SOURCE,
    Capture,
    Request,
    _usable,
)
from scripts.research.challenge_volume_stability import PICKS, score_snapshot
from scripts.research.observe_etf_trend import _deadline
from scripts.research.observe_stock_signal_lookback_pair import _open_read
from scripts.research.observe_volume_stability_opening_cap import (
    _close_time,
    _input_sessions,
    _pool_evidence,
)

PRICE_FIELDS = ("open", "high", "low", "close", "volume", "amount")


def _next_open(db: duckdb.DuckDBPyConnection, signal: date) -> date:
    rows = db.execute("""
        SELECT exchange, min(trade_date) FROM market.trading_calendar
        WHERE exchange IN ('SH', 'SZ') AND is_open AND trade_date > ?
        GROUP BY exchange ORDER BY exchange
    """, [signal]).fetchall()
    if len(rows) != 2 or rows[0][1] != rows[1][1]:
        raise ValueError("no shared published opening for the signal date")
    return rows[0][1]


def _status_row(
    payload: str, row_hash: str, request_params: str, signal: date, symbol: str,
    batch_start: datetime, batch_end: datetime, cutoff: datetime,
) -> dict[str, str] | None:
    """Validate the retained response, then find its one requested business key."""
    if not _close_time(signal) < batch_start <= batch_end < cutoff:
        return None
    body = json.loads(payload)
    batch = json.loads(request_params)
    canonical = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if len(canonical.encode()) > 64_000:
        raise ValueError("BaoStock response exceeds the stored packet bound")
    if sha256(canonical.encode()).hexdigest() != row_hash or batch["response_sha256"] != row_hash:
        raise ValueError("BaoStock response digest mismatch")
    observed = datetime.fromisoformat(batch["observed_at_utc"])
    if observed.utcoffset() is None or not _close_time(signal) < observed <= batch_start:
        raise ValueError("BaoStock observation time does not precede batch persistence")
    requested = body["request"]
    request = Request(symbol, date.fromisoformat(requested["start_date"]),
                      date.fromisoformat(requested["end_date"]), "d")
    if requested != request.parameters() or any(batch.get(k) != v for k, v in requested.items()):
        raise ValueError("BaoStock request and batch metadata conflict")
    capture = Capture(request, observed, body["fields"], body["rows"],
                      body["error_code"], body["error_message"])
    if not _usable(capture):
        raise ValueError("BaoStock stored response is malformed")
    rows = [row for row in capture.rows if row[0] == signal.isoformat()]
    return dict(zip(capture.fields, rows[0], strict=True)) if rows else None


def _compare_status(row: dict[str, str], market: tuple) -> str:
    prices, market_status = market[:6], market[6]
    if row["tradestatus"] != "1" or row["isST"] not in {"0", "1"}:
        raise ValueError("BaoStock trading or ST field is unavailable")
    if tuple(Decimal(row[field]) for field in PRICE_FIELDS) != prices:
        raise ValueError("BaoStock and trusted price or volume fields differ")
    status = row["isST"]
    if (market_status == "normal" and status != "0"
            or market_status not in (None, "unknown", "normal") and status == "0"):
        raise ValueError("BaoStock and trusted market status conflict")
    return status


def _witnesses(
    db: duckdb.DuckDBPyConnection, signal: date, symbols: list[str], cutoff: datetime,
) -> tuple[dict[str, tuple[str, tuple[int, ...]]], dict[str, str]]:
    prices = {row[0]: row[1:] for row in db.execute("""
        SELECT symbol, open, high, low, close, volume, amount, special_treatment_status
        FROM market.daily_bar
        WHERE trade_date=? AND symbol IN (SELECT unnest(?::VARCHAR[]))
          AND security_type='stock' AND adjust_type='none' AND quality_status='trusted'
          AND NOT coalesce(is_suspect,false) AND is_suspended=false
    """, [signal, symbols]).fetchall()}
    errors = {}
    seen = defaultdict(list)
    rows = db.execute("""
        SELECT json_extract_string(v.raw_payload,'$.request.symbol'), v.id, v.raw_payload,
               v.row_hash, b.request_params, b.started_at, b.finished_at
        FROM raw.vendor_snapshot v JOIN raw.import_batch b ON b.id=v.batch_id
            AND b.source_name=v.source_name AND b.dataset=v.dataset AND b.status='success'
        WHERE v.source_name=? AND v.dataset=? AND v.snapshot_date>=?
          AND b.started_at>? AND b.finished_at<?
          AND json_extract_string(v.raw_payload,'$.request.symbol')
              IN (SELECT unnest(?::VARCHAR[]))
          AND json_extract_string(v.raw_payload,'$.request.frequency')='d'
          AND try_cast(json_extract_string(v.raw_payload,'$.request.start_date') AS DATE)<=?
          AND try_cast(json_extract_string(v.raw_payload,'$.request.end_date') AS DATE)>=?
        ORDER BY v.id
    """, [SOURCE, DATASET, signal, _close_time(signal), cutoff, symbols, signal, signal]).fetchall()
    for symbol, identifier, payload, row_hash, params, start, end in rows:
        try:
            row = _status_row(payload, row_hash, params, signal, symbol, start, end, cutoff)
            if row is not None:
                value = _compare_status(row, prices[symbol])
                seen[symbol].append((identifier, value))
        except (ValueError, KeyError, TypeError, InvalidOperation) as exc:
            errors[symbol] = str(exc)
    usable = {}
    for symbol, evidence in seen.items():
        labels = {status for _, status in evidence}
        if len(labels) != 1:
            errors[symbol] = "conflicting BaoStock ST evidence"
        elif symbol not in errors:
            usable[symbol] = (labels.pop(), tuple(identifier for identifier, _ in evidence))
    return usable, errors


def _ordered_prefix(
    ranked: list[tuple[str, Decimal]], evidence: dict[str, tuple[str, tuple[int, ...]]],
    errors: dict[str, str], *, picks: int = PICKS,
) -> dict[str, Any]:
    """The first unresolved better-ranked name prevents a valid stopping point."""
    verified = []
    non_st = []
    for position, (symbol, score) in enumerate(ranked, start=1):
        proof = evidence.get(symbol)
        if proof is None or symbol in errors:
            return {"status": "unresolved_status_in_prefix", "prefix": verified,
                    "first_unresolved": {"rank": position, "symbol": symbol,
                                         "reason": errors.get(symbol, "no on-time ST evidence")}}
        status, ids = proof
        verified.append({"rank": position, "symbol": symbol, "cv20": score,
                         "baostock_is_st": status, "snapshot_ids": ids})
        if status == "0":
            non_st.append(symbol)
            if len(non_st) == picks:
                return {"status": "conditional_prefix_resolved", "prefix": verified,
                        "non_st_symbols": non_st, "untested_lower_ranks": len(ranked) - position}
    return {"status": "insufficient_non_st_members", "prefix": verified}


def audit(db: duckdb.DuckDBPyConnection, signal: date, now: datetime) -> dict[str, Any]:
    if now.utcoffset() is None or now <= _close_time(signal):
        raise ValueError("audit requires an actual observation after the signal-day close")
    days = _input_sessions(db, signal)
    opening = _next_open(db, signal)
    cutoff = min(now, _deadline(opening))
    ranked = score_snapshot(db, signal, require_normal_status=False)
    baseline_count = len(score_snapshot(db, signal))
    report = {"signal_date": signal, "evidence_cutoff": cutoff, "potential_price_pool": len(ranked),
              "original_normal_pool": baseline_count, "research_diagnostic_only": True}
    try:
        data_sha, batch_sha, _, _ = _pool_evidence(
            db, days, ranked, cutoff, require_raw_signal_status=False,
        )
    except ValueError as error:
        return {**report, "status": "price_pool_evidence_incomplete", "reason": str(error)}
    report.update(price_pool_sha256=data_sha, price_batches_sha256=batch_sha,
                  input_days=days)
    if len(ranked) < PICKS:
        return {**report, "status": "insufficient_price_pool"}
    verified, errors = _witnesses(db, signal, [symbol for symbol, _ in ranked], cutoff)
    return {**report, **_ordered_prefix(ranked, verified, errors)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--signal-date", required=True, type=date.fromisoformat)
    parser.add_argument("--database", type=Path, default=Path("data/stock_master.duckdb"))
    args = parser.parse_args()
    with _open_read(args.database.resolve(strict=True)) as db:
        now = datetime.now(UTC)
        report = audit(db, args.signal_date, now)
    print(json.dumps(report, default=str, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
