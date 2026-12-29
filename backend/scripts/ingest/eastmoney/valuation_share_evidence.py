"""Verify archived single-day Eastmoney pages for a separate, ex-post share review.

No network, schema, release or database writes. Only checked share observations
and receipts can leave this module. Published warm data always take precedence.
"""

import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Context, Decimal, DecimalException, localcontext
from hashlib import sha256
from typing import NamedTuple

import duckdb

from app.config.settings import settings
from app.data_sources.eastmoney import VALUATION_HISTORY_HOST
from app.repositories.market.price_limit_evidence import TRUSTED_STOCK_BAR
from app.services.price_value_historical_collection import DATASET, MAX_ROWS, PAGE_SIZE
from app.services.valuation_history_collection import (
    UNIVERSE_COVERAGE_FLOOR,
    ValuationHistoryCollector,
    evidence_hash,
)
from app.utils.trading_session import SHANGHAI

VERSION = "archived_share_review_v1"
MAX_DAYS = 40
MAX_SESSIONS = 120
MAX_PAGE_BYTES = 1_048_576
JOB = "price_value_historical_valuation_collect"
REPORT = "RPT_VALUEANALYSIS_DET"
SOURCE = "eastmoney"


class Rejected(ValueError):
    """Keep one invalid day out of the diagnostic without exposing raw data."""


class Batch(NamedTuple):
    batch_id: int
    batch_no: str
    job_id: int
    count: int
    started: datetime
    finished: datetime
    params: str
    metadata: str


class Share(NamedTuple):
    close: Decimal
    free_shares_a: Decimal
    source: str
    observed_at: str


@dataclass(frozen=True)
class Review:
    receipts: list[dict]
    shares: dict[tuple[str, date], Share]


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise Rejected("duplicate_json_key")
    return result


def _invalid_number(value):
    raise Rejected("invalid_number")


def _object(text) -> dict:
    obj = json.loads(text, parse_float=Decimal, object_pairs_hook=_unique,
                     parse_constant=_invalid_number)
    if not isinstance(obj, dict):
        raise Rejected("invalid_object")
    return obj


def _utc(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() != UTC.utcoffset(None):
        raise Rejected("invalid_observation_clock")
    return stamp


def _hash(value) -> str:
    return sha256(json.dumps(value, default=str, separators=(",", ":")).encode()).hexdigest()


def _filter(day: date) -> str:
    return f"(TRADE_DATE='{day}')"


def _batch(db, day: date) -> Batch | None:
    # Consult both requested and actual dates. Orphaned, failed and repeated
    # evidence is a reconciliation problem, never a reason to pick an older run.
    ids = db.execute("""
        SELECT id FROM raw.import_batch
          WHERE dataset=? AND ((request_params->>'filter')=? OR starts_with(batch_no, ?))
        UNION SELECT batch_id FROM raw.vendor_snapshot WHERE dataset=? AND snapshot_date=?
        UNION SELECT batch_id FROM metadata.job_log
          WHERE job_name=? AND (metadata->>'target_trade_date')=?
        LIMIT 2
    """, [DATASET, _filter(day), f"pv_hist_{day:%Y%m%d}_", DATASET, day, JOB, str(day)]).fetchall()
    if not ids:
        return None
    if len(ids) != 1:
        raise Rejected("multiple_batches")
    rows = db.execute("""
        SELECT b.id, b.batch_no, j.id, b.row_count, b.started_at, b.finished_at,
               b.request_params, j.metadata
        FROM raw.import_batch b JOIN metadata.job_log j ON j.batch_id=b.id
        WHERE b.id=? AND b.source_name=? AND b.source_type='api' AND b.dataset=?
          AND (SELECT count(*) FROM metadata.job_log x
               WHERE x.batch_id=b.id AND x.job_name=j.job_name)=1
          AND b.status='success' AND b.row_count BETWEEN 1 AND ?
          AND b.accepted_count=b.row_count AND b.rejected_count=0
          AND j.job_name=? AND j.job_type='import' AND j.status='success'
          AND j.rows_read=b.row_count AND j.rows_inserted=b.row_count
          AND j.rows_updated=0 AND j.rows_failed=0
          AND j.started_at<=b.started_at AND b.started_at<=b.finished_at
          AND b.finished_at<=j.finished_at AND j.finished_at<=now()
          AND length(j.metadata::VARCHAR)<=65536 AND length(b.request_params::VARCHAR)<=65536
        LIMIT 2
    """, [ids[0][0], SOURCE, DATASET, MAX_ROWS, JOB]).fetchall()
    if len(rows) != 1:
        raise Rejected("incomplete_or_ambiguous_receipt")
    return Batch(*rows[0])


def _manifest(day: date, batch: Batch) -> list[str]:
    params, job = _object(batch.params), _object(batch.metadata)
    count = (batch.count + PAGE_SIZE - 1) // PAGE_SIZE
    hashes = job.get("raw_page_hashes")
    if (
        any(type(n) is not int for n in (
            params["page_size"], job["batch_id"], job["supplier_total"], job["pages"],
        ))
        or not batch.batch_no.startswith(f"pv_hist_{day:%Y%m%d}_")
        or params["endpoint"] != VALUATION_HISTORY_HOST + "/api/data/v1/get"
        or params["report_name"] != REPORT or params["filter"] != _filter(day)
        or params["page_size"] != PAGE_SIZE or params["supplier_trade_date_verified"] is not False
        or job["supplier_trade_date_verified"] is not True
        or params["pit_verified"] is not False or job["pit_verified"] is not False
        or params["publication_scope"] != "raw_only" or job["publication_scope"] != "raw_only"
        or job["collection_mode"] != "historical_raw_only" or job["target_trade_date"] != str(day)
        or not params["code_version"] or params["code_version"] != job["code_version"]
        or params["observed_at_utc"] != job["observed_at_utc"]
        or not day < _utc(params["observed_at_utc"]).astimezone(SHANGHAI).date()
        or _utc(params["observed_at_utc"]) > batch.started
        or job["batch_no"] != batch.batch_no or job["batch_id"] != batch.batch_id
        or job["supplier_total"] != batch.count or job["pages"] != count
        or not isinstance(hashes, list) or len(hashes) != count or len(set(hashes)) != count
    ):
        raise Rejected("invalid_manifest")
    return hashes


def _pages(db, batch_id: int):
    cursor = db.execute("""
        SELECT id, snapshot_date, source_name, dataset, row_hash,
               CASE WHEN octet_length(encode(raw_payload::VARCHAR))<=?
                    THEN raw_payload::VARCHAR END
        FROM raw.vendor_snapshot WHERE batch_id=? ORDER BY id LIMIT ?
    """, [MAX_PAGE_BYTES, batch_id, MAX_ROWS // PAGE_SIZE + 1])
    while (row := cursor.fetchone()) is not None:
        yield row


def _page(items, day: date, observed: str, records: dict) -> None:
    """Check code, day, units and price at supplier precision. Keep no other metrics."""
    if not all(isinstance(item, dict) for item in items):
        raise Rejected("invalid_row")
    for row in ValuationHistoryCollector.build_rows(items, observed_at=observed):
        symbol = row["symbol"]
        if row["trade_date"] != day or symbol in records:
            raise Rejected("wrong_day_or_duplicate_symbol")
        price, free, total, cap = (
            row[k] for k in ("close", "free_shares_a", "total_shares", "float_market_cap")
        )
        if any(x is None or not 0 < x < 10**24 for x in (price, free, total, cap)):
            raise Rejected("invalid_share_fields")
        if (
            free > total or free != free.to_integral_value() or total != total.to_integral_value()
            or price != price.quantize(Decimal("0.0001")) or price * free != cap
        ):
            raise Rejected("inconsistent_share_units")
        records[symbol] = Share(price, free, SOURCE, observed)


def _verify(day: date, batch: Batch, pages) -> tuple[dict, str]:
    hashes = _manifest(day, batch)
    records, receipts = {}, []
    previous = batch.started
    for index, (key, actual, source, dataset, digest, raw) in enumerate(pages, 1):
        if raw is None or index > len(hashes):
            raise Rejected("oversized_or_extra_page")
        packet = _object(raw)
        fetched = _utc(packet["fetched_at_utc"])
        text = packet["response_json"]
        if (
            (actual, source, dataset) != (day, SOURCE, DATASET)
            or packet["endpoint"] != REPORT or packet["target_trade_date"] != str(day)
            or type(packet["page"]) is not int or packet["page"] != index
            or not previous <= fetched <= batch.finished
            or digest != hashes[index-1] or digest != evidence_hash(text)
        ):
            raise Rejected("invalid_page_evidence")
        body = _object(text)
        result = body["result"]
        items = result["data"]
        if (
            body["success"] is not True or type(result["count"]) is not int
            or type(result["pages"]) is not int or result["count"] != batch.count
            or result["pages"] != len(hashes) or not isinstance(items, list)
            or len(items) != min(PAGE_SIZE, batch.count - len(records))
        ):
            raise Rejected("invalid_pagination")
        _page(items, day, packet["fetched_at_utc"], records)
        receipts.append((key, digest, fetched))
        previous = fetched
    if len(receipts) != len(hashes) or len(records) != batch.count:
        raise Rejected("incomplete_pages")
    return records, _hash([VERSION, day, batch.batch_id, batch.job_id, batch.batch_no, receipts])


def _archive(day: date):
    # Hold the owner's read handle for at most one dated packet. Close it
    # before comparing to the warm data or requesting another observation.
    limits = {"threads": 1, "memory_limit": "384MB", "max_temp_directory_size": "0B"}
    with duckdb.connect(str(settings.metadata_db_path), read_only=True, config=limits) as db:
        db.execute("BEGIN TRANSACTION")
        batch = _batch(db, day)
        if batch is None:
            return None
        rows, digest = _verify(day, batch, _pages(db, batch.batch_id))
        return batch.batch_id, batch.job_id, rows, digest


def _trusted(warm, days: list[date]) -> dict:
    by_day = defaultdict(dict)
    if not days:
        return by_day
    cursor = warm.execute(f"""
        SELECT b.trade_date,b.symbol,b.close
        FROM market.daily_bar b
        WHERE b.trade_date BETWEEN ? AND ? AND {TRUSTED_STOCK_BAR}
          AND b.trade_date IN ({",".join("?" for _ in days)})
    """, [days[0], days[-1], *days])
    for chunk in iter(lambda: cursor.fetchmany(1024), []):
        for day, symbol, close in chunk:
            bucket = by_day[day]
            if bucket is None:
                continue
            if (
                not isinstance(close, Decimal) or not close.is_finite() or close <= 0
                or symbol in bucket or len(bucket) >= MAX_ROWS
            ):
                by_day[day] = None
            else:
                bucket[symbol] = close
    return by_day


def _confirm(trusted: dict, rows: dict) -> set:
    both = trusted.keys() & rows.keys()
    if not both or len(both) < UNIVERSE_COVERAGE_FLOOR * max(len(trusted), len(rows)):
        raise Rejected("coverage_below_floor")
    if any(rows[s].close != trusted[s] for s in both):
        raise Rejected("market_close_mismatch")
    return both


def review(warm, days: list[date], symbols: list[str], *, valuation: bool) -> Review:
    """Review only entirely unpublished days. Never return unrequested securities."""
    if (
        not 1 <= len(symbols) <= 20 or len(days) > MAX_SESSIONS
        or days != sorted(set(days)) or len(set(symbols)) != len(symbols)
    ):
        raise ValueError("invalid share review scope")
    published = set()
    has_view = warm.execute("""
        SELECT EXISTS (SELECT 1 FROM information_schema.tables
          WHERE table_schema='research' AND table_name='valuation_history')
    """).fetchone()[0]
    if valuation and not has_view:
        raise Rejected("missing_valuation_view")
    if days and has_view:
        published = {row[0] for row in warm.execute("""
            SELECT DISTINCT trade_date FROM research.valuation_history
            WHERE trade_date BETWEEN ? AND ?
        """, [days[0], days[-1]]).fetchall()}
    candidates = [d for d in days if d not in published]
    trusted = _trusted(warm, candidates[-MAX_DAYS:])
    omitted = set(candidates[:-MAX_DAYS])
    receipts, shares = [], {}
    unavailable = False
    with localcontext(Context(prec=64)):
        for day in days:
            state = dict(trade_date=day, status="reconcile")
            receipts.append(state)
            if day in published:
                state["reason"] = "already_published_day"
                continue
            if day in omitted:
                state["reason"] = "outside_review_limit"
                continue
            prices = trusted[day]
            if prices is None:
                state["reason"] = "invalid_trusted_universe"
                continue
            if not prices:
                state["reason"] = "no_trusted_closes"
                continue
            if unavailable:
                state["reason"] = "archive_read_unavailable"
                continue
            try:
                packet = _archive(day)
                if packet is None:
                    state.update(status="missing_archive")
                    continue
                batch, job, rows, digest = packet
                state.update(
                    batch_id=batch, job_id=job, archive_sha256=digest, rows=len(rows),
                    trusted_closes=len(prices), prices_sha256=_hash(sorted(prices.items())),
                )
                confirmed = _confirm(prices, rows)
            except Rejected as error:
                state["reason"] = str(error)
            except (KeyError, TypeError, ValueError, AttributeError, DecimalException,
                    OverflowError, RecursionError):
                state["reason"] = "malformed_evidence"
            except (OSError, duckdb.Error):
                unavailable = True
                state["reason"] = "archive_read_unavailable"
            else:
                selected = sorted(confirmed.intersection(symbols))
                state.update(status="reviewed", matched=len(confirmed), symbols=selected)
                for symbol in selected:
                    shares[symbol, day] = rows[symbol]
    return Review(receipts, shares)
