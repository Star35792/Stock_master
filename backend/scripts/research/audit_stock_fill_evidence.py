"""After replay, reconcile inferred fills with independent unadjusted daily receipts."""

import argparse
import json
from collections import Counter
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import duckdb
from sqlalchemy import create_engine, text

from app.config.settings import settings
from app.data_sources.baostock_status import normalize_symbol
from scripts.ingest.baostock_daily_status import _daily_from_receipts, _receipts
from scripts.ingest.collect_baostock_execution_evidence import DATASET, SOURCE, Request
from scripts.research import replay_dynamic_stock_pool as replay
from scripts.research.audit_stock_reference_dependence import recent
from scripts.research.audit_stock_touch_windows import _read_receipt

TRADES = "4e6e9aff8a736510b27580285042fec4f8927de00d6cabc9a55f0dd664539ca7"
MISSING = {date(2025, 12, 31): 20, date(2026, 7, 6): 31}
GAP_SHA256 = "a88742da1379cc9d9c9884bb3b7fa75239c385f596ed8bf70f2bbaf39738175e"
DAILY_SHA256 = "7151272244f84f60a78e93b2dd4a32ba6cf0432e2795359fc65a24831225c645"
PRICE = ("open", "high", "low", "close")


def daily_rows(path, days, as_of):
    if as_of.utcoffset() is None:
        raise ValueError("require an aware audit cutoff")
    engine = create_engine(f"duckdb:///{path.as_posix()}", connect_args={"read_only": True})
    rows, evidence = {}, {}
    try:
        with engine.connect() as db:
            for day in sorted(days):
                receipts = list(_receipts(db, day, finished_before=as_of))
                if day in MISSING and not receipts:
                    continue
                if len(receipts) != 1:
                    raise ValueError(f"expected a unique successful daily source on {day}")
                _, meta = _daily_from_receipts(day, receipts)
                finished = db.scalar(text("""
                    SELECT finished_at FROM raw.import_batch
                    WHERE id=:batch AND source_type='api' AND status='success'
                """), dict(batch=meta["batch_id"]))
                observed = datetime.fromisoformat(meta["observed_at_utc"])
                if not finished or not observed <= finished < as_of:
                    raise ValueError("full-day receipt outside audit cutoff")
                evidence[str(day)] = meta
                _, payload = receipts[0]
                for data in payload["rows"]:
                    row = dict(zip(payload["fields"], data, strict=True))
                    key = normalize_symbol(row["code"]), day
                    if key in rows:
                        raise ValueError("duplicate daily observation")
                    if key in days[day]:
                        rows[key] = row
    finally:
        engine.dispose()
    return rows, evidence


def reconcile(bar, prior, row, *, expected_st="0"):
    if (
        row["date"] != str(bar.trade_date) or normalize_symbol(row["code"]) != bar.symbol
        or row["adjustflag"] != "3" or prior.symbol != bar.symbol
        or prior.trade_date >= bar.trade_date
        or any(b.source_name == SOURCE or not b.source_name or b.adjust_type != "none"
               or b.is_suspended is not False or b.quality_status != "trusted" or b.is_suspect
               or (b.selected_raw_id is not None and b.selected_raw_id <= 0)
               or not all(x and x > 0 for x in (b.open, b.close, b.volume, b.amount))
               for b in (bar, prior))
    ):
        raise ValueError("unbound or ineligible quote")
    if expected_st not in ("0", "1"):
        raise ValueError("unclassified risk warning")
    if (row["tradestatus"], row["isST"]) != ("1", expected_st):
        return "status"
    values = {k: Decimal(row[k]) for k in (*PRICE, "preclose", "volume", "amount")}
    if any(not x.is_finite() or x <= 0 for x in values.values()):
        raise ValueError("invalid daily price or turnover")
    if (min(values["open"], values["close"]) < values["low"]
            or max(values["open"], values["close"]) > values["high"]):
        raise ValueError("inconsistent daily range")
    if values["preclose"] != prior.close:
        return "previous_close"
    if any(values[k] != getattr(bar, k) for k in PRICE):
        return "price"
    if values["volume"] != bar.volume:
        return "volume"
    if values["amount"] != bar.amount:
        return "amount"
    return "matched"


def fill_days(report, trades, inputs, adjacent):
    if report["accounts"]["adjacent"]["trades_sha256"] != TRADES or replay.digest(trades) != TRADES:
        raise ValueError("baseline trades changed")
    days = {}
    for trade in trades:
        key = trade.symbol, trade.trade_date
        if key not in adjacent.adjacent_keys:
            continue
        if (
            key in days.setdefault(trade.trade_date, set())
            or trade.symbol in inputs.events.get(trade.trade_date, {})
            or adjacent.status[key] != "normal"
            or adjacent.bands[key][0] != "inferred_pre_close"
            or inputs.audit.bands[key][0] != "missing_reference"
        ):
            raise ValueError("ambiguous or non-ordinary inferred fill")
        days[trade.trade_date].add(key)
    if (
        sum(map(len, days.values())) != 299
        or {d: len(days.get(d, ())) for d in MISSING} != MISSING
    ):
        raise ValueError("unexpected inferred fill population")
    return days


def compare(days, sessions, inputs, rows, *, st_sales=frozenset()):
    previous = dict(zip(sessions[1:], sessions, strict=False))
    records = []
    missing = []
    differences = []
    for day, keys in sorted(days.items()):
        for key in sorted(keys):
            symbol = key[0]
            if key not in rows:
                missing.append(key)
                continue
            prior = inputs.quotes[symbol, previous[day]]
            bar = inputs.quotes[key]
            if (prior.trade_date, bar.trade_date) != (previous[day], day):
                raise ValueError("bars must bind adjacent sessions")
            result = reconcile(bar, prior, rows[key], expected_st="1" if key in st_sales else "0")
            if result in ("volume", "amount"):
                differences.append(dict(
                    symbol=symbol, day=day, reason=result,
                    volume_delta=Decimal(rows[key]["volume"]) - bar.volume,
                    amount_delta=Decimal(rows[key]["amount"]) - bar.amount,
                ))
            records.append((
                symbol, day, result, bar.selected_raw_id, prior.selected_raw_id,
                prior.close, rows[key]["preclose"],
            ))
    return dict(
        counts=dict(Counter(r[2] for r in records)), missing=len(missing),
        both_raw_ids=sum(r[3] is not None and r[4] is not None for r in records),
        matched_with_both_ids=sum(r[2] == "matched" and None not in r[3:5] for r in records),
        turnover_differences=differences, rows_sha256=replay.digest(records),
        missing_sha256=replay.digest(missing),
    ), missing



def targeted_rows(db, keys, as_of):
    """Accept one successful, exact single-session capture per missing symbol and date."""
    if as_of.utcoffset() is None or len(keys) != len(set(keys)):
        raise ValueError("require distinct requests and an aware cutoff")
    rows, evidence = {}, []
    for symbol, day in keys:
        request = Request(symbol, day, day, "d")
        receipts = db.execute("""
            SELECT v.id, v.row_hash, b.request_params, b.row_count, b.accepted_count,
                   b.rejected_count, b.source_type, b.id
            FROM raw.vendor_snapshot v JOIN raw.import_batch b ON b.id=v.batch_id
            WHERE v.source_name=? AND v.dataset=? AND v.snapshot_date=?
              AND b.dataset=v.dataset AND b.source_name=v.source_name
              AND b.status='success' AND b.finished_at<?
              AND json_extract_string(b.request_params,'$.frequency')='d'
              AND json_extract_string(b.request_params,'$.symbol')=?
              AND json_extract_string(b.request_params,'$.start_date')=?
              AND json_extract_string(b.request_params,'$.end_date')=?
            ORDER BY v.id
        """, [SOURCE, DATASET, day, as_of, symbol, str(day), str(day)]).fetchall()
        if not receipts:
            continue
        if len(receipts) != 1:
            raise ValueError("ambiguous targeted receipts")
        snapshot, digest, metadata, count, accepted, rejected, kind, batch_id = receipts[0]
        snapshots = db.execute(
            "SELECT count(*) FROM raw.vendor_snapshot WHERE batch_id=?", [batch_id],
        ).fetchone()[0]
        meta = json.loads(metadata)
        if (
            (kind, snapshots, count, accepted, rejected) != ("api", 1, 1, 1, 0)
            or meta.get("research_scope") != "raw_only"
            or meta.get("pit_verified") is not False
            or any(meta.get(k) != v for k, v in request.parameters().items())
        ):
            raise ValueError("invalid targeted request metadata")
        batch, observed_at, payload = _read_receipt(db, request, snapshot, as_of)
        if len(payload) != 1:
            raise ValueError("expected a single daily observation")
        rows[symbol, day] = payload[0]
        evidence.append(dict(
            symbol=symbol, day=day, snapshot_id=snapshot, batch_id=batch, sha256=digest,
            observed_at=observed_at,
        ))
    return rows, evidence


def run(as_of=None):
    report, inputs, sessions, adjacent, trades = recent()
    days = fill_days(report, trades, inputs, adjacent)
    path = Path(settings.metadata_db_path).resolve(strict=True)
    as_of = as_of or datetime.now(UTC)
    rows, daily = daily_rows(path, days, as_of)
    before, gaps = compare(days, sessions, inputs, rows)
    del before["turnover_differences"]  # Repeated in the combined audit.
    if (
        replay.digest(daily) != DAILY_SHA256 or before["missing_sha256"] != GAP_SHA256
        or len(gaps) != 51 or Counter(day for _, day in gaps) != MISSING
    ):
        raise ValueError("changed full-day evidence or gap population")
    with duckdb.connect(path.as_posix(), read_only=True) as db:
        extra, receipts = targeted_rows(db, gaps, as_of)
    if rows.keys() & extra.keys():
        raise ValueError("would overwrite daily evidence")
    after, missing = compare(days, sessions, inputs, rows | extra)
    return dict(
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, audit_cutoff_utc=as_of.astimezone(UTC).isoformat(),
        release=report["release"], market_sha256=report["market_sha256"],
        control_sha256=report["control_sha256"], test_days=report["test_days"],
        signals_sha256=report["signals_sha256"], trades_sha256=TRADES,
        equity_sha256=report["accounts"]["adjacent"]["equity_sha256"],
        daily=daily, targeted=receipts, daily_only=before, combined=after, missing_keys=missing,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", type=datetime.fromisoformat, help="Post-replay audit cutoff")
    result = run(parser.parse_args().as_of)
    print(json.dumps(
        result, default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ))
