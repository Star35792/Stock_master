"""Bounded audit of existing execution receipts. Never fetch, publish or return minute bars."""

import json
import re
from collections import defaultdict
from datetime import UTC, date, datetime, time
from decimal import Context, Decimal, DecimalException, localcontext
from hashlib import sha256
from itertools import product
from typing import NamedTuple

from app.utils.trading_session import SHANGHAI
from scripts.ingest.collect_baostock_execution_evidence import (
    DATASET,
    MINUTE_FIELDS,
    SOURCE,
    Request,
)
from scripts.ingest.price_volume_bounds import feasible_prints

MAX_RECORDS = 240


class DailyTotals(NamedTuple):
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    amount: Decimal


class Receipt(NamedTuple):
    batch_id: int | None
    snapshot_id: int | None
    snapshot_date: date | None
    success: bool | None
    started_at: datetime | None
    settings_json: str | None
    payload_json: str | None
    digest: str | None


class Invalid(ValueError):
    pass


def _object(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise Invalid("duplicate_json_key")
    return data


def _candidates(db, names, codes, days):
    """Find both ends independently before joining anything carrying a payload."""
    dates = list(map(str, days))
    args = [DATASET, MINUTE_FIELDS, names, list(codes), dates, dates]
    batches = db.execute("""
        SELECT id FROM raw.import_batch
        WHERE dataset=?
          AND ((request_params->>'frequency')='5' OR (request_params->>'fields')=?)
          AND ((request_params->>'symbol') IN (SELECT unnest(?))
               OR (request_params->>'code') IN (SELECT unnest(?)))
          AND ((request_params->>'start_date') IN (SELECT unnest(?))
               OR (request_params->>'end_date') IN (SELECT unnest(?)))
        LIMIT ?
    """, [*args, MAX_RECORDS+1]).fetchall()
    snapshots = db.execute("""
        SELECT batch_id FROM raw.vendor_snapshot
        WHERE dataset=?
          AND (json_extract_string(raw_payload,'$.request.frequency')='5'
               OR json_extract_string(raw_payload,'$.request.fields')=?
               OR json_extract_string(raw_payload,'$.fields[1]')='time'
               OR regexp_full_match(json_extract_string(raw_payload,'$.rows[0][1]'), '[0-9]{17}'))
          AND (json_extract_string(raw_payload,'$.request.symbol') IN (SELECT unnest(?))
               OR json_extract_string(raw_payload,'$.request.code') IN (SELECT unnest(?))
               OR (json_extract_string(raw_payload,'$.request.symbol') IS NULL
                   AND json_extract_string(raw_payload,'$.request.code') IS NULL
                   AND json_extract_string(raw_payload,'$.rows[0][2]') IN (SELECT unnest(?))))
          AND (json_extract_string(raw_payload,'$.request.start_date') IN (SELECT unnest(?))
               OR json_extract_string(raw_payload,'$.request.end_date') IN (SELECT unnest(?))
               OR snapshot_date IN (SELECT unnest(?)))
        LIMIT ?
    """, [*args[:4], list(codes), *args[4:], days, MAX_RECORDS+1]).fetchall()
    ids = {row[0] for row in batches+snapshots}
    if max(len(batches), len(snapshots), len(ids)) > MAX_RECORDS or None in ids:
        raise Invalid("invalid_minute_candidate_count")
    return sorted(ids)


def _load(db, ids):
    """Recover all counterparts, including duplicates, failed or mismatching responses."""
    if not ids:
        return []
    return db.execute("""
        WITH b AS (
            SELECT * FROM raw.import_batch WHERE id IN (SELECT unnest(?))
        ), v AS (
            SELECT * FROM raw.vendor_snapshot WHERE batch_id IN (SELECT unnest(?))
        )
        SELECT b.id, v.id, v.snapshot_date,
               b.source_name=? AND v.source_name=? AND b.source_type='api'
               AND b.dataset=? AND v.dataset=? AND count(*) OVER (PARTITION BY b.id)=1
               AND b.status='success' AND b.error_message IS NULL AND b.file_path IS NULL
               AND b.row_count=48 AND b.accepted_count=48 AND b.rejected_count=0
               AND b.started_at<=b.finished_at AND b.finished_at<=now(),
               b.started_at,
               CASE WHEN length(b.request_params::VARCHAR)<=4096 THEN b.request_params END,
               CASE WHEN length(v.raw_payload::VARCHAR)<=128000 THEN v.raw_payload END,
               v.row_hash
        FROM b FULL OUTER JOIN v ON b.id=v.batch_id
        ORDER BY b.id, v.id LIMIT ?
    """, [ids, ids, SOURCE, SOURCE, DATASET, DATASET, MAX_RECORDS+1]).fetchall()


def _keys(header, names, codes, lookup, snapshot_date=None):
    symbols = {header.get("symbol"), codes.get(header.get("code"))}.intersection(names)
    dates = {header.get("start_date"), header.get("end_date"), str(snapshot_date)}
    return {(symbol, lookup[d]) for symbol, d in product(symbols, dates.intersection(lookup))}


def _group(db, names, days):
    codes = {Request(s, days[0], days[0], "5").vendor_code: s for s in names}
    rows = _load(db, _candidates(db, names, codes, days))
    if len(rows) > MAX_RECORDS:
        raise Invalid("too_many_minute_receipts")
    lookup = {str(d): d for d in days}
    groups = defaultdict(list)
    for row in rows:
        receipt = Receipt(*row)
        if ((receipt.snapshot_id is not None and not receipt.payload_json)
                or (receipt.batch_id is not None and not receipt.settings_json)):
            raise Invalid("invalid_or_oversized_receipt")
        params = json.loads(receipt.settings_json or "{}", object_pairs_hook=_object)
        data = json.loads(receipt.payload_json or "{}", object_pairs_hook=_object)
        targets = _keys(params, names, codes, lookup)
        header = data.get("request") or {}
        if not header.get("symbol") and not header.get("code") and data.get("rows"):
            first = data["rows"][0]
            if isinstance(first, list) and len(first) >= 3:
                header = dict(header, code=first[2])
        targets |= _keys(header, names, codes, lookup, receipt.snapshot_date)
        if not targets:
            raise Invalid("unidentified_minute_receipt")
        for key in targets:
            groups[key].append((receipt, params, data))
    return groups


def _values(row, stamp, request):
    if (not isinstance(row, list) or len(row) != 10 or not all(type(x) is str for x in row)
            or row[:3] != [str(request.end), stamp.strftime("%Y%m%d%H%M%S000"), request.vendor_code]
            or row[-1] != "3"):
        raise Invalid("wrong_minute_identity_or_time")
    if not all(re.fullmatch(r"[0-9]{1,20}(?:\.[0-9]{1,4})?", x) for x in row[3:-1]):
        raise Invalid("invalid_amount_or_price")
    bar = DailyTotals(*map(Decimal, row[3:-1]))
    if any(x % Decimal("0.01") for x in bar) or bar.volume % 1 or not feasible_prints(
        *(int(x * 100) for x in bar[:4]), int(bar.volume), int(bar.amount * 100),
    ):
        raise Invalid("inconsistent_minute_values")
    return bar


def _inspect(symbol, day, ends, receipt, params, data):
    req = Request(symbol, day, day, "5")
    if (receipt.success is not True
            or any(type(i) is not int or i <= 0 for i in (receipt.batch_id, receipt.snapshot_id))
            or receipt.snapshot_date != day):
        raise Invalid("incomplete_or_failed_batch")
    encoded = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    if len(encoded) > 64_000 or sha256(encoded).hexdigest() != receipt.digest:
        raise Invalid("payload_mismatch")
    stamp = params["observed_at_utc"]
    observed = datetime.fromisoformat(stamp)
    if (observed.utcoffset() != UTC.utcoffset(None) or stamp != observed.isoformat()
            or not datetime.combine(day, time(15), SHANGHAI) <= observed <= receipt.started_at
            or params != dict(req.parameters(), observed_at_utc=stamp,
                              response_sha256=receipt.digest, research_scope="raw_only",
                              pit_verified=False)
            or params["pit_verified"] is not False or data.get("request") != req.parameters()
            or data.get("fields") != req.fields.split(",") or data.get("error_code") != "0"
            or data.get("error_message") != "" or not isinstance(data.get("rows"), list)
            or len(data["rows"]) != 48):
        raise Invalid("inconsistent_minute_metadata")
    with localcontext(Context(prec=64)):
        bars = [_values(x, end, req) for x, end in zip(data["rows"], ends, strict=True)]
        return DailyTotals(
            bars[0].open, max(b.high for b in bars), min(b.low for b in bars), bars[-1].close,
            sum(b.volume for b in bars), sum(b.amount for b in bars),
        )


def inspect(db, names: list[str], calendar: dict[date, tuple[datetime, ...]]) -> dict:
    """Return receipt metadata and day aggregates for reconciliation only."""
    if (not 1 <= len(names) <= 8 or len(set(names)) != len(names) or not 1 <= len(calendar) <= 20
            or any(len(ends) != 48 for ends in calendar.values())):
        raise Invalid("invalid_minute_scope")
    groups = _group(db, names, list(calendar))
    output = {}
    for key in product(names, calendar):
        items = groups[key]
        if not items:
            output[key] = ({"status": "missing_archive"}, None)
            continue
        if len(items) > 1:
            output[key] = (dict(status="reconcile", reason="multiple_receipts", count=len(items)),
                           None)
            continue
        receipt, params, data = items[0]
        record = dict(
            batch_id=receipt.batch_id, snapshot_id=receipt.snapshot_id, status="reconcile",
        )
        totals = None
        try:
            totals = _inspect(*key, calendar[key[1]], receipt, params, data)
        except Invalid as exc:
            record["reason"] = str(exc)
        except (ValueError, KeyError, TypeError, DecimalException, OverflowError, AttributeError):
            record["reason"] = "malformed_minute_receipt"
        else:
            record.update(
                status="checked", sha256=receipt.digest, observed=params["observed_at_utc"],
            )
        output[key] = record, totals
    return output
