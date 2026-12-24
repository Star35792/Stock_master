"""Bounded, exact-day reconciliation of validated BaoStock evidence in DuckDB."""

from __future__ import annotations

import json
from collections import Counter
from datetime import date, datetime
from hashlib import sha256

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.data_sources.baostock_status import (
    BASIC_DATASET,
    BASIC_FIELDS,
    HISTORY_DATASET,
    SOURCE,
    STATUS_FIELDS_LIST,
    BasicCapture,
    normalize_symbol,
    usable_basic,
    vendor_code,
)

LEGACY_FIELDS = ["date", "code", "tradestatus", "isST"]
# Bit 1: suspended. Bit 0: ST, including on a suspended date. 4: after outDate.
FLAGS = {("1", "0"): 0, ("1", "1"): 1, ("0", "0"): 2, ("0", "1"): 3}
_WINDOW = 64


def digest(payload: dict) -> str:
    body = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return sha256(body.encode()).hexdigest()


def _basic_capture(snapshot) -> BasicCapture:
    payload = snapshot.raw_payload
    if isinstance(payload, str):
        payload = json.loads(payload)
    if (
        digest(payload) != snapshot.row_hash
        or payload.get("request") != {"endpoint": "query_stock_basic", "fields": BASIC_FIELDS}
    ):
        raise ValueError("invalid basic snapshot identity")
    capture = BasicCapture(
        datetime.fromisoformat(payload["observed_at_utc"]),
        payload["fields"], payload["rows"], payload["error_code"], payload["error_message"],
    )
    if not usable_basic(capture) or capture.observed_at.utcoffset() is None:
        raise ValueError("invalid basic observation")
    return capture


def basic_evidence(db: Session, batch_id: int | None = None):
    query = """
        SELECT s.id,s.batch_id,s.row_hash,s.raw_payload,b.accepted_count,b.row_count
        FROM raw.vendor_snapshot s JOIN raw.import_batch b ON s.batch_id=b.id
        WHERE s.source_name=:source AND s.dataset=:dataset AND b.status='success'
          AND s.source_name=b.source_name AND s.dataset=b.dataset
    """
    params = {"source": SOURCE, "dataset": BASIC_DATASET}
    if batch_id is not None:
        query += " AND s.batch_id=:batch"
        params["batch"] = batch_id
    result = db.execute(text(query + " ORDER BY s.id DESC LIMIT 1"), params).first()
    if result is None:
        return None
    rows = _basic_capture(result).rows
    if len(rows) != result.accepted_count or len(rows) != result.row_count:
        raise ValueError("incomplete basic receipt")
    return result, rows


def _retain_delist_batches(db: Session, basic, universe, start, end):
    """Keep a prior batch only if the original successful receipt proves that date."""
    batches = db.scalars(text("""
        SELECT DISTINCT batch_id FROM market.security_status_event
        WHERE source_name='baostock' AND status='delisted'
          AND trade_date BETWEEN :start AND :end AND batch_id<>:current
    """), {"start": start, "end": end, "current": basic.batch_id}).all()
    for batch_id in batches:
        prior = basic_evidence(db, batch_id)
        if prior is None:
            raise ValueError("missing prior basic receipt")
        valid = [
            normalize_symbol(code) for code, _, _, out, kind, status in prior[1]
            if kind == "1" and status == "0"
            and universe.get(normalize_symbol(code), (None, None))[1] == date.fromisoformat(out)
        ]
        db.execute(text("""
            UPDATE bs_stage AS t SET batch_id=:batch
            FROM market.security_status_event e
            WHERE t.symbol=e.symbol AND t.trade_date=e.trade_date AND t.flag=4
              AND e.status='delisted' AND e.source_name='baostock' AND e.batch_id=:batch
              AND t.symbol IN (SELECT unnest(CAST(:valid AS VARCHAR[])))
        """), {"valid": valid, "batch": batch_id})


def evidence(db: Session):
    """Read bounded ID ranges. Avoid materializing every JSON document in one vector."""
    params = {"source": SOURCE, "dataset": HISTORY_DATASET}
    condition = """
        FROM raw.vendor_snapshot s JOIN raw.import_batch b ON b.id=s.batch_id
        WHERE s.dataset=:dataset AND s.source_name=:source AND b.status='success'
          AND s.dataset=b.dataset AND s.source_name=b.source_name
    """
    expected = {}
    for batch in db.execute(text("""
        SELECT id,row_count,accepted_count,request_params FROM raw.import_batch
        WHERE source_name=:source AND dataset=:dataset AND status='success'
    """), params):
        details = batch.request_params
        if isinstance(details, str):
            details = json.loads(details)
        if batch.row_count != batch.accepted_count or batch.row_count < 1:
            raise ValueError(f"invalid successful batch {batch.id}")
        expected[batch.id] = (batch.row_count, Counter(details["symbols"]))
    counts, members = Counter(), {}
    ids = db.scalars(text("SELECT s.id " + condition + " ORDER BY s.id"), params).all()
    for offset in range(0, len(ids), _WINDOW):
        group = ids[offset : offset + _WINDOW]
        rows = db.execute(
            text("SELECT s.id,s.batch_id,s.row_hash,s.raw_payload " + condition
                 + " AND s.id BETWEEN :lo AND :hi ORDER BY s.id"),
            {**params, "lo": group[0], "hi": group[-1]},
        ).all()
        if [r.id for r in rows] != group:
            raise ValueError("status snapshot identity changed during read")
        for row in rows:
            payload = row.raw_payload
            if isinstance(payload, str):
                payload = json.loads(payload)
            if digest(payload) != row.row_hash:
                raise ValueError(f"invalid status snapshot hash {row.id}")
            counts[row.batch_id] += len(payload["rows"])
            members.setdefault(row.batch_id, Counter())[payload["request"]["symbol"]] += 1
            yield row, payload
    if expected != {k: (v, members[k]) for k, v in counts.items()}:
        raise ValueError("history receipts differ from successful batch totals or symbols")


def checked_rows(payload: dict):
    request = payload["request"]
    symbol = request["symbol"]
    code = vendor_code(symbol)
    fields = payload["fields"]
    start, end = date.fromisoformat(request["start_date"]), date.fromisoformat(request["end_date"])
    if (
        fields not in (STATUS_FIELDS_LIST, LEGACY_FIELDS)
        or request["fields"] != ",".join(fields)
        or request["code"] != code
        or request["endpoint"] != "query_history_k_data_plus"
        or request["frequency"] != "d"
        or request["adjustflag"] != "3"
        or payload["error_code"] != "0"
        or datetime.fromisoformat(payload["observed_at_utc"]).utcoffset() is None
        or not 1 <= len(payload["rows"]) <= 4000
    ):
        raise ValueError(f"invalid history contract {symbol}")
    previous = None
    for values in payload["rows"]:
        if len(values) != len(fields) or (len(fields) == 4 and values[1] != code):
            raise ValueError(f"invalid history row or code {symbol}")
        day = date.fromisoformat(values[0])
        flag = FLAGS.get((values[-2], values[-1]))
        if flag is None or not start <= day <= end or (previous and day <= previous):
            raise ValueError(f"invalid history observation {symbol} {day}")
        previous = day
        yield day, flag


def _flush(db, chunk):
    if chunk:
        db.execute(
            text("""
                INSERT INTO bs_stage
                SELECT item.symbol, unnest(item.days), item.batch_id, unnest(item.flags)
                FROM (SELECT unnest(CAST(:data AS STRUCT(
                    symbol VARCHAR, days DATE[], batch_id BIGINT, flags UTINYINT[])[]
                )) AS item)
            """),
            {"data": chunk},
        )
        chunk.clear()


def stage(db: Session, basic, basic_rows, start: date, end: date) -> dict:
    """Use only observations within both lifetimes. Quarantined rows stay in raw."""

    if end < start:
        raise ValueError("invalid publication window")
    db.execute(text("""
        CREATE TEMP TABLE bs_stage (
            symbol VARCHAR, trade_date DATE, batch_id BIGINT, flag UTINYINT
        )
    """))
    stocks = {
        r.symbol: (r.list_date, r.delist_date)
        for r in db.execute(text(
            "SELECT symbol,list_date,delist_date FROM market.security WHERE security_type='stock'"
        ))
    }
    universe = {}
    for code, _, listed, out, kind, _ in basic_rows:
        if kind == "1":
            symbol = normalize_symbol(code)
            listed = date.fromisoformat(listed)
            out = date.fromisoformat(out) if out else None
            local_start, local_end = stocks.get(symbol, (None, None))
            if local_end and local_end != out:
                raise ValueError(f"delist date conflict {symbol}: {local_end} vs {out}")
            universe[symbol] = (max(listed, local_start or listed), out)
    calendar = {"SH": set(), "SZ": set()}
    for exchange, day in db.execute(text("""
        SELECT exchange,trade_date FROM market.trading_calendar
        WHERE exchange IN ('SH','SZ') AND is_open AND trade_date BETWEEN :start AND :end
    """), {"start": start, "end": end}):
        calendar[exchange].add(day)
    if not all(calendar.values()):
        raise ValueError("no open SH/SZ dates in requested window")
    counters = Counter()
    hashes = sha256(basic.row_hash.encode())
    chunk = []
    seen = set()
    for row, payload in evidence(db):
        symbol = payload["request"]["symbol"]
        if symbol not in universe or (symbol not in stocks and not universe[symbol][1]):
            raise ValueError(f"history missing security master: {symbol}")
        listed, out = universe[symbol]
        dates, flags = [], []
        existing = {}
        if symbol in seen:
            # Never allow two conflicting successes to select the winner by insertion order.
            _flush(db, chunk)
            existing = dict(db.execute(text(
                "SELECT trade_date,flag FROM bs_stage WHERE symbol=:symbol"
            ), {"symbol": symbol}).all())
        for day, flag in checked_rows(payload):
            counters["raw_rows"] += 1
            if not start <= day <= end:
                continue
            if day < listed or (out and day > out):
                counters["outside_lifetime"] += 1
                continue
            if day not in calendar[symbol[-2:]]:
                raise ValueError(f"non-trading date {symbol} {day}")
            if day in existing:
                if existing[day] != flag:
                    raise ValueError(f"conflicting source observations {symbol} {day}")
                counters["overlaps"] += 1
                continue
            dates.append(day)
            flags.append(flag)
        hashes.update(f"{row.id}:{row.batch_id}:{row.row_hash}".encode())
        seen.add(symbol)
        if dates:
            chunk.append(dict(symbol=symbol, days=dates, flags=flags, batch_id=row.batch_id))
        if len(chunk) >= _WINDOW:
            _flush(db, chunk)
    _flush(db, chunk)
    if not seen:
        raise ValueError("no successful history snapshots")
    for symbol, (_, out) in universe.items():
        if out and out < end:
            days = sorted(d for d in calendar[symbol[-2:]] if d > out)
            if days:
                chunk.append(dict(symbol=symbol, days=days, batch_id=basic.batch_id,
                                  flags=[4] * len(days)))
        if len(chunk) >= _WINDOW:
            _flush(db, chunk)
    _flush(db, chunk)
    _retain_delist_batches(db, basic, universe, start, end)
    db.execute(text("""
        CREATE TEMP VIEW bs_expected AS
        SELECT *, CASE flag WHEN 0 THEN 'normal' WHEN 1 THEN 'st'
                 WHEN 4 THEN 'delisted' ELSE 'suspended' END AS status
        FROM bs_stage
    """))
    _check_effective_conflicts(db)
    return {**counters, "source_sha256": hashes.hexdigest(), "symbols": len(seen)}


def reconcile(db: Session, start: date, end: date) -> dict:
    """Reconcile by year so the join working set does not scale with all of history."""
    total = missing = 0
    for year in range(start.year, end.year + 1):
        bounds = {"lo": max(start, date(year, 1, 1)), "hi": min(end, date(year, 12, 31))}
        result = db.execute(text("""
            WITH src AS (
                SELECT * FROM bs_expected WHERE trade_date BETWEEN :lo AND :hi
            ), stored AS (
                SELECT symbol, trade_date, batch_id, status,
                    CASE WHEN status='suspended'
                         THEN json_extract_string(raw_payload, '$.isST') END AS suspended_st
                FROM market.security_status_event
                WHERE source_name='baostock' AND trade_date BETWEEN :lo AND :hi
            )
            SELECT count(*), count(*) FILTER (WHERE stored.symbol IS NULL),
                count(*) FILTER (WHERE src.symbol IS NULL OR
                    (stored.symbol IS NOT NULL AND (
                        src.status IS DISTINCT FROM stored.status
                        OR src.batch_id IS DISTINCT FROM stored.batch_id
                        OR (src.flag IN (2,3) AND stored.suspended_st IS DISTINCT FROM
                            CASE src.flag WHEN 3 THEN '1' ELSE '0' END)
                    )))
            FROM src FULL OUTER JOIN stored USING(symbol,trade_date)
        """), bounds).one()
        if result[2]:
            raise ValueError(f"{year}: {result[2]} conflicting or untraceable published events")
        total += result[0]
        missing += result[1]
    if total != db.scalar(text("SELECT count(*) FROM bs_stage")):
        raise ValueError("duplicate published statuses")
    return {"expected": total, "missing": missing}


def _check_effective_conflicts(db: Session) -> None:
    conflict = db.execute(text("""
        SELECT s.symbol,s.trade_date FROM bs_expected s
        JOIN market.security_status_event e ON s.symbol=e.symbol
         AND (s.trade_date=e.trade_date OR s.trade_date BETWEEN e.effective_from AND e.effective_to)
        WHERE (e.source_name <> 'baostock' OR e.effective_from IS NOT NULL)
          AND s.status<>e.status LIMIT 1
    """)).first()
    if conflict:
        raise ValueError(f"conflicting effective status {conflict}")


def insert_missing(db: Session, start: date, end: date) -> None:
    db.execute(text("""
        INSERT INTO market.security_status_event
            (symbol,trade_date,status,source_name,source_type,batch_id,raw_payload,note)
        SELECT symbol,trade_date,status,'baostock','api',batch_id,
            CASE WHEN flag IN (1,2,3) THEN json_object(
                'tradestatus', CASE WHEN flag=1 THEN '1' ELSE '0' END,
                'isST', CASE WHEN flag IN (1,3) THEN '1' ELSE '0' END) END,
            CASE WHEN flag IN (1,3) THEN 'BaoStock isST=1; ST 与 *ST 未细分'
                 WHEN flag=4 THEN 'BaoStock outDate; 退市后状态' END
        FROM bs_expected ANTI JOIN (
            SELECT symbol,trade_date FROM market.security_status_event
            WHERE source_name='baostock' AND trade_date BETWEEN :lo AND :hi
        ) USING(symbol,trade_date)
    """), {"lo": start, "hi": end})
