"""Publish the reviewed 510300 history from pinned raw receipts, without network reads."""

from __future__ import annotations

import json
import re
from base64 import b64decode
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.data_sources import DailyBarRecord, SecurityRecord
from app.database.session import SessionLocal
from app.models.market import CorporateAction
from app.models.raw import RawDailyBar, RawVendorSnapshot
from app.repositories.market import (
    DailyBarRepository,
    SecurityRepository,
    TradingCalendarRepository,
)
from app.repositories.market.corporate_action import CorporateActionRepository
from app.repositories.raw import RawDailyBarImportRepository
from app.services.daily_bar_market_builder import DailyBarMarketBuildService
from app.services.hithink_collection import _to_raw_daily_bar
from app.utils.duckdb_write_lock import duckdb_write_lock
from scripts.ingest.collect_510300_research_evidence import (
    DATASET,
    END,
    START,
    SYMBOL,
    exact_prices,
)

SINA, TENCENT, DISTRIBUTIONS, YAHOO, THS, REFERENCE = 11597, 11598, 11599, 11600, 11611, 11612
NOTICE_IDS = tuple(range(11601, 11611))
ISSUER_SOURCE = "510300_fund_notice_reconciled"
PRICE_FIELDS = ("open", "high", "low", "close", "volume", "amount")


def receipt(db: Session, row_id: int, source: str) -> list:
    row = db.get(RawVendorSnapshot, row_id)
    if row is None or row.source_name != source or row.dataset != DATASET:
        raise ValueError(f"missing pinned ETF receipt {row_id}")
    content = row.raw_payload
    encoded = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    if (
        (content["symbol"], content["start"], content["end"]) != (SYMBOL, str(START), str(END))
        or sha256(encoded.encode()).hexdigest() != row.row_hash
    ):
        raise ValueError(f"ETF receipt checksum mismatch {row_id}")
    return content["rows"]


def verified_prices(
    db: Session, days: set[date],
) -> dict[date, tuple[str, DailyBarRecord]]:
    sina_rows = receipt(db, SINA, "sina_via_akshare")
    ths_rows = receipt(db, THS, "ths_etf_00")
    sina = exact_prices(sina_rows, (1, 2, 3, 4))
    tencent = exact_prices(receipt(db, TENCENT, "tencent"), (1, 3, 4, 2))
    ths = exact_prices(ths_rows, (1, 2, 3, 4))
    yahoo = exact_prices(
        receipt(db, YAHOO, "yahoo_finance"), (1, 2, 3, 4),
        float_tolerance=Decimal("0.000001"),
    )
    if set(sina) != days or set(tencent) != days:
        raise ValueError("ETF source dates differ from trusted trading calendar")
    conflicts = {day for day in days if sina[day] != tencent[day]}
    if set(ths) != conflicts or set(yahoo) != conflicts:
        raise ValueError("ETF conflict evidence coverage is incomplete")
    for day in conflicts:
        if not ths[day] == tencent[day] == yahoo[day]:
            raise ValueError(f"ETF price conflict cannot be resolved on {day}")
    found = {}
    for source, rows, snapshot_id, peers in (
        ("sina_via_akshare", sina_rows, SINA, [TENCENT]),
        ("ths_etf_00", ths_rows, THS, [SINA, TENCENT, YAHOO]),
    ):
        for row in rows:
            day = date.fromisoformat(row[0])
            if source == "sina_via_akshare" and day in conflicts:
                continue
            values = [Decimal(str(value)) for value in row[1:7]]
            if any(not value.is_finite() or value <= 0 for value in values):
                raise ValueError(f"ETF price or amount is invalid on {day}")
            record = DailyBarRecord(
                SYMBOL, day, "none", *values,
                raw_payload={"raw_snapshot_id": snapshot_id, "comparison_snapshot_ids": peers,
                             "publisher": "510300_exact_ohlc_v1"},
            )
            found[day] = (source, record)
    return found


def verified_distributions(db: Session, days: set[date]) -> list[CorporateAction]:
    vendor = {}
    for row in receipt(db, DISTRIBUTIONS, "eastmoney_via_akshare"):
        ex_date = date.fromisoformat(row["除息日"])
        if not START <= ex_date <= END:
            continue
        amount = re.fullmatch(r"每10份派现金([0-9.]+)元", row["每10份分红"])
        if amount is None or ex_date in vendor:
            raise ValueError(f"ETF dividend amount or duplicate event on {ex_date}")
        vendor[ex_date] = (
            date.fromisoformat(row["权益登记日"]), date.fromisoformat(row["分红发放日"]),
            Decimal(amount.group(1)) / 10,
        )
    result = []
    for row_id in NOTICE_IDS:
        [event] = receipt(db, row_id, "issuer_disclosure")
        document = b64decode(event["pdf_base64"], validate=True)
        digest = event["pdf_sha256"]
        if not document.startswith(b"%PDF-") or sha256(document).hexdigest() != digest:
            raise ValueError(f"ETF issuer PDF checksum mismatch {row_id}")
        announced_day, record_day, ex_date, payment_day = (
            date.fromisoformat(event[key])
            for key in ("announced_date", "record_date", "ex_date", "payment_date")
        )
        amount = Decimal(event["cash_per_share"])
        if (
            not announced_day < record_day < ex_date <= payment_day
            or not {record_day, ex_date, payment_day} <= days
            or not amount.is_finite() or amount <= 0
            or vendor.pop(ex_date, None) != (record_day, payment_day, amount)
        ):
            raise ValueError(f"ETF distribution conflicts with corroborating evidence: {row_id}")
        result.append(CorporateAction(
            symbol=SYMBOL, action_type="cash_dividend", ex_date=ex_date, record_date=record_day,
            payment_date=payment_day, cash_dividend=amount, source_name=ISSUER_SOURCE,
            source_event_id=digest, raw_payload={
                "raw_snapshot_id": row_id, "comparison_snapshot_id": DISTRIBUTIONS,
                "disclosed_on": str(announced_day),
            },
        ))
    if vendor:
        raise ValueError("ETF distribution set contains unmatched dates")
    return result


def check_prices(db: Session, expected: dict[date, tuple[str, DailyBarRecord]]) -> int:
    rows, count = DailyBarRepository().list_by_symbol(
        db, symbol=SYMBOL, adjust_type="none", start_date=START, end_date=END,
        quality_status=None, limit=3000,
    )
    if not count:
        return 0
    if count != len(expected):
        raise ValueError("existing ETF market history is partial")
    lineage = {raw.id: raw for raw in db.scalars(select(RawDailyBar).where(
        RawDailyBar.id.in_([row.selected_raw_id for row in rows]),
    ))}
    for row in rows:
        if row.trade_date not in expected:
            raise ValueError(f"unexpected existing ETF day: {row.trade_date}")
        source, target = expected[row.trade_date]
        raw = lineage.get(row.selected_raw_id)
        if (
            row.source_name != source or row.security_type != "etf"
            or row.quality_status != "trusted" or row.is_suspect
            or raw is None or (raw.symbol, raw.trade_date, raw.security_type, raw.adjust_type,
                               raw.source_name) != (SYMBOL, row.trade_date, "etf", "none", source)
            or raw.raw_payload != target.raw_payload
            or any(getattr(raw, field) != getattr(target, field) for field in PRICE_FIELDS)
            or any(getattr(row, field) != getattr(target, field) for field in PRICE_FIELDS)
        ):
            raise ValueError(f"ETF market row differs from reviewed evidence: {row.trade_date}")
    return count


def publish(db: Session) -> dict:
    days = set(TradingCalendarRepository().list_open_dates(
        db, exchange="SH", start_date=START, end_date=END,
    ))
    if len(days) != 2507:
        raise ValueError("ETF publication expects exactly 2507 SSE sessions")
    prices = verified_prices(db, days)
    dividends = verified_distributions(db, days)
    [reference] = receipt(db, REFERENCE, "sse_issuer_reference")
    listing = date.fromisoformat(reference["list_date"])
    securities = SecurityRepository()
    current = securities.get_by_symbol(db, symbol=SYMBOL)
    if current is not None and (
        current.security_type, current.exchange, current.currency, current.list_date
    ) != (
        "etf", "SH", "CNY", listing,
    ):
        raise ValueError("existing ETF master metadata conflicts")
    action_repository = CorporateActionRepository()
    prior_actions = action_repository.list_for_symbols_date_range(
        db, symbols={SYMBOL}, start_date=START, end_date=END,
    )
    action_fields = (
        "ex_date", "record_date", "payment_date", "cash_dividend", "source_event_id",
        "action_type", "source_name", "raw_payload", "bonus_share_ratio", "transfer_share_ratio",
        "rights_issue_ratio", "rights_issue_price", "split_ratio",
    )
    if prior_actions and (
        len(prior_actions) != len(dividends) or any(
            any(getattr(old, key) != getattr(new, key) for key in action_fields)
            for old, new in zip(prior_actions, sorted(dividends, key=lambda item: item.ex_date),
                                strict=True)
        )
    ):
        raise ValueError("existing ETF corporate actions conflict")

    prior_count = check_prices(db, prices)
    if bool(prior_count) != bool(prior_actions):
        raise ValueError("existing ETF market publication is incomplete")
    if current is None:
        securities.upsert_many(
            db,
            records=[
                SecurityRecord(SYMBOL, SYMBOL, reference["name"], "etf", "SH", "CNY", listing)
            ],
            source_name=f"sse_issuer_reference:{REFERENCE}",
        )
    raw_repository = RawDailyBarImportRepository()
    batches = {}
    if not prior_count:
        for source in ("sina_via_akshare", "ths_etf_00"):
            records = [record for name, record in prices.values() if name == source]
            batch = raw_repository.create_batch(
                db, batch_no=f"etf_pub_{uuid4().hex}", source_name=source, source_type="api",
                dataset="daily_bar",
                request_params={"symbol": SYMBOL, "publisher": "510300_exact_ohlc_v1",
                                "raw_snapshot_ids": [SINA, TENCENT, YAHOO, THS]},
            )
            rows = [_to_raw_daily_bar(
                batch_id=batch.id, source_name=source, source_type="api",
                source_priority=50, record=record, security_type="etf",
            ) for record in records]
            index = raw_repository.load_daily_bar_content_index(
                db, source_name=source, start_date=START, end_date=END, adjust_type="none",
            )
            inserted = raw_repository.add_daily_bars_if_changed(db, rows, content_index=index)
            raw_repository.finish_batch(
                db, batch, status="success", row_count=len(rows),
                accepted_count=inserted, rejected_count=0,
            )
            batches[source] = batch.id
        db.flush()
        DailyBarMarketBuildService().build_from_raw(
            db, symbols=[SYMBOL], start_date=START, end_date=END, adjust_type="none", commit=False,
        )
        if check_prices(db, prices) != len(days):
            raise ValueError("ETF market publication did not produce trusted coverage")
    if not prior_actions:
        action_repository.add_many(db, dividends)
    return {"symbol": SYMBOL, "trusted_bars": len(days), "cash_distributions": len(dividends),
            "normalized_batches": batches, "bar_history_reused": bool(prior_count),
            "published_at_utc": datetime.now(UTC).isoformat()}


def main() -> None:
    with duckdb_write_lock(timeout_seconds=10), SessionLocal() as db:
        result = publish(db)
        db.commit()
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
