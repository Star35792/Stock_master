"""Trace conflicting treatment labels to physical, pinned daily-bar inputs.

This repository only returns market keys, evidence classifications and hashes.
A missing input never demonstrates that a particular field was absent.
"""

import hashlib
import json
import re
from collections import Counter, defaultdict, namedtuple
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import duckdb

from app.data_sources import baostock_status as bao
from app.database import lake_binding
from app.database.shared_lake import logical_files

BAR_FIELDS = (
    "symbol",
    "trade_date",
    "selected_raw_id",
    "source_name",
    "security_type",
    "adjust_type",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "amount",
    "pre_close",
    "limit_up",
    "limit_down",
    "special_treatment_status",
    "quality_status",
    "is_suspect",
    "is_suspended",
    "source_count",
)
RAW_FIELDS = (
    "symbol",
    "trade_date",
    "id",
    *BAR_FIELDS[3:16],
    "is_suspended",
    "batch_id",
    "row_hash",
    "imported_at",
    "raw_payload",
)


MarketQuote = namedtuple("MarketQuote", BAR_FIELDS)
SourceQuote = namedtuple("SourceQuote", (*RAW_FIELDS, "batch_source", "dataset", "batch_status"))


def bar_identity(bar):
    return MarketQuote(*(getattr(bar, name) for name in BAR_FIELDS))


@dataclass(frozen=True)
class CheckedConflict:
    quote: MarketQuote
    event_state: str
    event_source: str
    event_batch: int


def _fingerprint(rows):
    return hashlib.sha256(json.dumps(rows, default=str, sort_keys=True).encode()).hexdigest()


def _layer_inputs(files):
    """Each projected raw layer must represent the entire original partition set."""
    physical = {}
    folders = defaultdict(dict)
    for key, layer in files.items():
        path = Path(key)
        if len(path.parts) >= 4 and path.parents[2].name == "daily_bar":
            folders[path.parents[2]][path] = layer
        else:
            physical[path] = layer
    shared = {}
    for folder, group in folders.items():
        expected = logical_files(folder)
        if expected is None:
            physical.update(group)
            continue
        if ({p.relative_to(folder).as_posix() for p in group} != set(expected)
                or set(group.values()) != {folder.parents[1].name}):
            raise ValueError("incomplete or misidentified mapped daily layer")
        shared[folder] = folder.parents[1].name
    return physical, shared


def _check_schemas(con, paths):
    schemas = defaultdict(set)
    for file, name in con.execute(
        "SELECT file_name,name FROM parquet_schema(?)", [paths]
    ).fetchall():
        schemas[Path(file)].add(name)
    if any(not set(RAW_FIELDS).issubset(schemas[Path(path)]) for path in paths):
        raise ValueError("physical daily partition lacks lineage columns")


def _physical_rows(con, files, identifiers):
    """Check ID uniqueness before any date/symbol/quality filter or warm view dedup."""
    if not identifiers:
        return {}
    if not files:
        raise ValueError("no pinned raw daily partitions")
    physical, shared = _layer_inputs(files)
    inputs = []
    if physical:
        paths = [str(p) for p in physical]
        _check_schemas(con, paths)
        inputs.append(("filename", "read_parquet(?, filename=true, hive_partitioning=false)",
                       [paths]))
    for folder in shared:
        scan = lake_binding.layer_scan(folder)
        columns = {row[0] for row in con.execute(f"DESCRIBE FROM {scan}").fetchall()}
        if not set(RAW_FIELDS).issubset(columns):
            raise ValueError("mapped daily layer lacks lineage columns")
        inputs.append(("?", scan, [str(folder)]))
    cols = ",".join("r." + field for field in RAW_FIELDS)
    copies = defaultdict(list)
    layers = {**physical, **shared}
    for filename, relation, args in inputs:
        rows = con.execute(
            f"""
            SELECT {filename} AS origin,{cols},b.source_name,b.dataset,b.status
            FROM {relation} r
            LEFT JOIN control.raw.import_batch b ON b.id=r.batch_id
            WHERE r.id IN (SELECT unnest(CAST(? AS BIGINT[])))
            ORDER BY r.id,origin
        """,
            [*args, sorted(identifiers)],
        ).fetchall()
        for origin, *values in rows:
            original = SourceQuote(*values)
            copies[original.id].append((layers[Path(origin)], original))
    for matches in copies.values():
        matches.sort(key=lambda item: item[0])
    return copies


def _matches_dump(raw):
    """Recompute the dump importer's JSON hash before checking its normalized values."""
    if not raw.raw_payload or hashlib.sha256(raw.raw_payload.encode()).hexdigest() != raw.row_hash:
        return False
    fields = dict(
        open="open_price",
        high="high_price",
        low="low_price",
        close="close_price",
        volume="volume",
        amount="turnover",
    )
    data = json.loads(raw.raw_payload, parse_float=Decimal)
    if set(data) != {"thscode", "currency", "interval", "adjusted", "date_ms", *fields.values()}:
        return False
    return (
        data["thscode"].upper() == raw.symbol
        and data["adjusted"] == raw.adjust_type
        and data["interval"] == "1d"
        and data["currency"] == "CNY"
        and date(1970, 1, 1) + timedelta(days=(data["date_ms"] + 28_800_000) // 86_400_000)
        == raw.trade_date
        and all(
            Decimal(data[name]).quantize(Decimal("0.0001"), ROUND_HALF_UP) == getattr(raw, key)
            for key, name in fields.items()
        )
    )


def _classify(bar, copies):
    if not copies:
        return "no_pinned_receipt"
    if len({layer for layer, _ in copies}) != len(copies):
        return "duplicate_within_layer"
    if len({data for _, data in copies}) != 1:
        return "ambiguous_raw_id"
    raw = copies[0][1]
    if (
        raw.id != bar.selected_raw_id
        or not raw.id
        or not bar.source_name
        or any(
            getattr(bar, k) != getattr(raw, k)
            for k in (
                "symbol",
                "trade_date",
                "source_name",
                "security_type",
                "adjust_type",
                "open",
                "high",
                "low",
                "close",
                "volume",
                "amount",
            )
        )
        or bar.quality_status != "trusted"
        or bar.is_suspect is not False
        or bar.is_suspended is not False
        or bar.source_count != 1
        or raw.is_suspended is not False
        or not all(
            value and value > 0
            for value in (bar.open, bar.high, bar.low, bar.close, bar.volume, bar.amount)
        )
        or not bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high
        or (raw.pre_close is not None and raw.pre_close != bar.pre_close)
    ):
        return "mismatched_quote"
    if not re.fullmatch(r"[0-9a-fA-F]{64}", raw.row_hash or ""):
        return "unverified_row_hash"
    if (
        not raw.batch_id
        or not raw.imported_at
        or raw.batch_source != bar.source_name
        or raw.dataset != "daily_bar"
        or raw.batch_status != "success"
    ):
        return "unverified_batch"
    if any(v is not None for v in (raw.limit_up, raw.limit_down, raw.special_treatment_status)):
        return "reported_field"
    if raw.source_name != "hithink_finance_dump":
        return "unsupported_payload"
    if not _matches_dump(raw):
        return "mismatched_payload"
    return "unreported_fields"


def _event_receipts(con, rows):
    """Check the exact source snapshot and flags for each requested market event."""
    wanted = {
        (batch, symbol, day)
        for symbol, day, *_, batch, count, verified in rows
        if count == 1 and verified
    }
    if not wanted:
        return {}
    batches = sorted({k[0] for k in wanted})
    symbols = sorted({k[1] for k in wanted})
    snapshots = con.execute(
        """
        SELECT s.id,s.batch_id,s.dataset,s.snapshot_date,s.row_hash,s.raw_payload
        FROM control.raw.vendor_snapshot s JOIN control.raw.import_batch b ON b.id=s.batch_id
        WHERE b.source_name=s.source_name AND b.dataset=s.dataset AND s.source_name=?
          AND s.batch_id IN (SELECT unnest(?))
          AND (s.dataset=? OR (s.dataset=? AND
               json_extract_string(s.raw_payload,'$.request.symbol') IN (SELECT unnest(?))))
        ORDER BY s.id
    """,
        [bao.SOURCE, batches, bao.DAILY_DATASET, bao.HISTORY_DATASET, symbols],
    )
    found = defaultdict(list)
    while chunk := snapshots.fetchmany(32):
        for snapshot, batch, dataset, as_of, digest, payload in chunk:
            data = json.loads(payload)
            if bao.digest(data) != digest:
                raise ValueError(f"invalid status receipt hash {snapshot}")
            if dataset == bao.HISTORY_DATASET:
                requested = data["request"]["symbol"]
                if data["request"]["end_date"] != str(as_of):
                    raise ValueError(f"invalid history snapshot date {snapshot}")
                flags = ((requested, d, flag) for d, flag in bao.checked_rows(data))
            else:
                flags = ((s, as_of, bao.FLAGS[v]) for s, v in bao.daily_flags(data, as_of).items())
            for symbol, day, flag in flags:
                key = (batch, symbol, day)
                if key in wanted:
                    found[key].append((snapshot, digest, flag))
    return found


def audit_conflicts(con: duckdb.DuckDBPyConnection, start: date, end: date, files):
    """Identify only normal/ST contradictions. Mixed or incomplete events stay blocked."""
    cols = ",".join("b." + field for field in BAR_FIELDS)
    rows = con.execute(
        f"""
        WITH events AS (
            SELECT e.symbol,e.trade_date, min(e.status) AS state, min(e.source_name) AS source,
                   min(e.batch_id) AS batch, count(*) AS n,
                   bool_or(e.status='normal') AS has_normal,
                   bool_or(e.status IN ('st','star_st')) AS has_st,
                   bool_and(coalesce(e.source_name=i.source_name AND i.status='success'
                     AND i.dataset IN ('baostock_status_history','baostock_daily_ashare')
                     AND e.source_name='baostock',false)) AS verified
            FROM control.market.security_status_event e
            LEFT JOIN control.raw.import_batch i ON i.id=e.batch_id
            WHERE e.trade_date BETWEEN ? AND ?
            GROUP BY e.symbol,e.trade_date
        )
        SELECT {cols},e.state,e.source,e.batch,e.n,e.verified
        FROM market.daily_bar b JOIN events e USING(symbol,trade_date)
        WHERE b.trade_date BETWEEN ? AND ?
          AND b.security_type='stock' AND b.adjust_type='none'
          AND b.quality_status='trusted' AND b.is_suspect IS FALSE
          AND right(b.symbol,3) IN ('.SH','.SZ')
          AND ((e.has_normal
                AND lower(trim(b.special_treatment_status)) IN ('st','*st','star_st'))
            OR (e.has_st
                AND lower(trim(b.special_treatment_status)) IN ('normal','none')))
        ORDER BY b.symbol,b.trade_date
    """,
        [start, end, start, end],
    ).fetchall()
    if len({row[:2] for row in rows}) != len(rows):
        raise ValueError("duplicate conflict key")
    physical = _physical_rows(con, files, {row[2] for row in rows if row[2]})
    receipts = _event_receipts(con, rows)
    decisions = {}
    counts = Counter()
    by_symbol = defaultdict(Counter)
    proof = []
    rejected = []
    matched = 0
    for row in rows:
        quote = MarketQuote(*row[:-5])
        state, source, batch, n, verified = row[-5:]
        copies = physical.get(quote.selected_raw_id, [])
        reason = _classify(quote, copies) if n == 1 and verified else "ambiguous_event"
        records = receipts.get((batch, quote.symbol, quote.trade_date), [])
        # BaoStock's isST flag does not distinguish ST from *ST.
        if len(records) == 1 and records[0][2] == int(state != "normal"):
            matched += 1
        elif reason != "ambiguous_event":
            reason = "unverified_event_receipt"
        if reason == "unreported_fields":
            decisions[quote[:2]] = CheckedConflict(quote, state, source, batch)
        else:
            rejected.append((quote.symbol, quote.trade_date, reason))
        counts[reason] += 1
        by_symbol[quote[0]][reason] += 1
        proof.append((row, copies, records, reason))
    return decisions, dict(
        conflicts=len(rows),
        symbols=len(by_symbol),
        classes=dict(counts),
        matched_event_receipts=matched,
        rejected=rejected,
        per_symbol={s: dict(c) for s, c in by_symbol.items()},
        copies=dict(Counter(len(physical.get(row[2], [])) for row in rows)),
        evidence_sha256=_fingerprint(proof),
    )
