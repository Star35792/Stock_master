"""Reconcile the frozen 2012–2016 ETF challenge window with exchange records."""

from __future__ import annotations

import argparse
import json
from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
from functools import partial
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.data_sources import DailyBarRecord, TradingDayRecord
from app.models.market import CorporateAction
from app.models.raw import RawDailyBar
from app.repositories.market import (
    CorporateActionRepository,
    DailyBarRepository,
    SecurityRepository,
    TradingCalendarRepository,
)
from app.repositories.raw import RawDailyBarImportRepository
from app.services.daily_bar_market_builder import DailyBarMarketBuildService
from app.services.hithink_collection import _to_raw_daily_bar
from app.utils.duckdb_write_lock import duckdb_write_lock
from scripts.ingest.advance_510300_research_market import SINA_URL, _body, fetch_sina_history
from scripts.ingest.collect_510300_research_evidence import (
    SYMBOL,
    TENCENT_URL,
    exact_prices,
    store,
    tencent,
)

START, END = date(2012, 5, 28), date(2016, 7, 22)
SESSIONS = 1013
DATASET = "etf_510300_early_evidence"
SSE_SOURCE = "sse_510300_early_unadjusted"
SSE_BAR_URL = "https://yunhq.sse.com.cn:32042/v1/sh1/dayk/510300"
CALENDAR_SOURCE = "sse_calendar_510300_early"
CALENDAR_URLS = [
    "https://www.sse.com.cn/aboutus/mediacenter/hotandd/c/c_20150912_3988508.shtml",
    "https://www.sse.com.cn/aboutus/mediacenter/hotandd/c/c_20150912_3988635.shtml",
    "https://www.sse.com.cn/aboutus/mediacenter/hotandd/c/c_20150912_3988725.shtml",
    "https://www.sse.com.cn/disclosure/dealinstruc/closed/list/c/c_20160104_3979217.shtml",
    "https://www.sse.com.cn/disclosure/dealinstruc/closed/list/c/c_20160104_3979337.shtml",
    "https://www.sse.com.cn/disclosure/announcement/general/c/c_20151224_4027676.shtml",
]
HOLIDAYS = {
    2012: [(622, 624), (930, 1007)],
    2013: [(101, 103), (209, 215), (404, 406), (429, 501), (610, 612), (919, 921), (1001, 1007)],
    2014: [(101, 101), (131, 206), (405, 407), (501, 503), (531, 602), (906, 908), (1001, 1007)],
    2015: [(101, 103), (218, 224), (405, 406), (501, 503), (620, 622), (903, 905), (1001, 1007)],
    2016: [(101, 103), (207, 213), (402, 404), (430, 502), (609, 611)],
}
CALENDAR_SHA = "d676078c19e124f58fa1e77dbe08f1b432f6bcb380fc050a83216dce523bc48a"
DIVIDEND_NETWORK = "https://www.sse.com.cn/disclosure/fund/announcement/c"
# Announced, recorded, ex, paid, yuan per unit, exchange PDF, checked byte hash.
DIVIDENDS = (
    ("2012-12-12", "2012-12-17", "2012-12-18", "2012-12-24", "0.033",
     "2012-12-12/510300_20121212_1.pdf",
     "dbb0b83f1b47b148338ffa69cb8959372626207893b7daea4739ad79463676be"),
    ("2014-01-15", "2014-01-20", "2014-01-21", "2014-01-27", "0.048",
     "2014-01-14/510300_20140115_1.pdf",
     "3c74e29e7ddac830b7181748b0eb00ddafcf8a72bd9d07ab2c88550ffb91cb44"),
    ("2015-01-14", "2015-01-19", "2015-01-20", "2015-01-23", "0.035",
     "2015-01-13/510300_20150114_1.pdf",
     "1edb820f5efe41a0f28f7bd05dfdaf454e0dde97894a4101f6b9570c1b2bf3db"),
    ("2016-01-14", "2016-01-19", "2016-01-20", "2016-01-25", "0.051",
     "2016-01-14/510300_20160114_1.pdf",
     "d8db54b96a9e4fffd77ce98d0d4702e4b4601887e48ed738785d7f661b530759"),
)
FIELDS = ("open", "high", "low", "close", "volume", "amount")


def exchange_days() -> list[date]:
    sessions = []
    for offset in range((END - START).days + 1):
        day = START + timedelta(days=offset)
        md = day.month * 100 + day.day
        if day.weekday() < 5 and not any(lo <= md <= hi for lo, hi in HOLIDAYS[day.year]):
            sessions.append(day)
    encoded = json.dumps([str(day) for day in sessions], separators=(",", ":")).encode()
    if len(sessions) != SESSIONS or sha256(encoded).hexdigest() != CALENDAR_SHA:
        raise ValueError("SSE early calendar does not match the reviewed schedule")
    return sessions


def _sse_history() -> list[list]:
    result = []
    for start in range(0, SESSIONS, 200):
        stop = min(start + 200, SESSIONS)
        payload = json.loads(_body(SSE_BAR_URL, params={
            "select": "date,open,high,low,close,volume,amount",
            "begin": start, "end": stop, "period": "day",
        }))
        if (
            str(payload["code"]) != "510300" or payload["total"] < SESSIONS
            or payload["begin"] != start or payload["end"] != stop
            or len(payload["kline"]) != stop - start
        ):
            raise ValueError("incomplete or misidentified SSE daily-bar page")
        result.extend(payload["kline"])
    return result


def _sina_history() -> list[dict]:
    return [
        row for row in fetch_sina_history()
        if str(START) <= row["date"][:10] <= str(END)
    ]


def _dividend_pdf(manifest: tuple[str, ...]) -> dict:
    announced, record, ex, pay, cash, suffix, digest = manifest
    url = f"{DIVIDEND_NETWORK}/{suffix}"
    body = _body(url, byte_limit=512_000)
    if not body.startswith(b"%PDF") or sha256(body).hexdigest() != digest:
        raise ValueError(f"archived exchange issuer PDF differs for {announced}")
    return {
        "announced_date": announced, "record_date": record, "ex_date": ex,
        "payment_date": pay, "cash_per_share": cash, "bytes_source_url": url,
        "pdf_sha256": digest, "pdf_base64": b64encode(body).decode("ascii"),
    }


def validate_prices(
    official: list[list], sina_rows: list[dict], tencent_rows: list[list[str]], days: list[date],
) -> tuple[list[DailyBarRecord], list[dict]]:
    date_strings = [f"{row[0]:08d}" for row in official]
    official_dates = [date.fromisoformat(day) for day in date_strings]
    primary = exact_prices(
        [[str(day), *row[1:]] for day, row in zip(official_dates, official, strict=True)],
        (1, 2, 3, 4),
    )
    sina = exact_prices(
        [[row["date"][:10], *(row[field] for field in FIELDS[:4])] for row in sina_rows],
        (1, 2, 3, 4),
    )
    other = exact_prices(tencent_rows, (1, 3, 4, 2))
    if official_dates != days or set(sina) != set(days) or set(other) != set(days):
        raise ValueError("early exchange and vendor sessions lack full independent coverage")
    records, differences = [], []
    for day, row in zip(days, official, strict=True):
        if primary[day] not in (sina[day], other[day]):
            raise ValueError(f"exchange ETF OHLC lacks vendor corroboration on {day}")
        if sina[day] != other[day]:
            differences.append({
                "date": day, "exchange_close": primary[day][3],
                "sina_close": sina[day][3], "tencent_close": other[day][3],
            })
        volume, amount = (Decimal(str(value)) for value in row[5:])
        if volume <= 0 or amount <= 0 or not primary[day][2] <= amount / volume <= primary[day][1]:
            raise ValueError(f"SSE trade units disagree with quoted price range on {day}")
        records.append(DailyBarRecord(SYMBOL, day, "none", *primary[day], volume, amount))
    return records, differences


def _archive(db: Session, label: str, endpoint: str, rows: list) -> dict:
    return store(db, label, endpoint, rows, dataset=DATASET, start=START, end=END)


def _publish(db: Session, days: list[date], records: list[DailyBarRecord], receipts: dict) -> dict:
    security = SecurityRepository().get_by_symbol(db, symbol=SYMBOL)
    if security is None or (
        security.exchange, security.currency, security.security_type, security.list_date
    ) != ("SH", "CNY", "etf", START):
        raise ValueError("early publication requires the previously reviewed ETF listing identity")
    calendar = TradingCalendarRepository()
    market = DailyBarRepository()
    actions = CorporateActionRepository()
    initial_actions = actions.list_for_symbols_date_range(
        db, symbols={SYMBOL}, start_date=START, end_date=END,
    )
    market_params = {"symbol": SYMBOL, "adjust_type": "none", "start_date": START, "end_date": END,
                     "quality_status": None, "limit": 1500}
    original_market, market_count = market.list_by_symbol(db, **market_params)
    existing_days = calendar.list_open_dates(db, exchange="SH", start_date=START, end_date=END)
    if market_count or initial_actions or existing_days:
        if market_count != len(days) or sorted(existing_days) != days:
            raise ValueError("existing early-window publication is incomplete")
        expected_events = [
            (ex, pay, record, Decimal(amount), digest, receipts[announced]["id"], announced)
            for announced, record, ex, pay, amount, _, digest in DIVIDENDS
        ]
        found_events = [
            (str(row.ex_date), str(row.payment_date), str(row.record_date),
             row.cash_dividend, row.source_event_id, row.raw_payload.get("raw_snapshot_id"),
             row.raw_payload.get("disclosed_on")) for row in initial_actions
        ]
        if found_events != expected_events or any(
            row.action_type != "cash_dividend"
            or row.source_name != "510300_fund_notice_reconciled"
            or any(getattr(row, field) is not None for field in (
                "bonus_share_ratio", "transfer_share_ratio", "rights_issue_ratio",
                "rights_issue_price", "split_ratio",
            ))
            for row in initial_actions
        ):
            raise ValueError("existing early-window distributions changed")
    else:
        calendar.upsert_many(db, records=[TradingDayRecord("SH", day) for day in days],
                             source_name=CALENDAR_SOURCE)
        repository = RawDailyBarImportRepository()
        batch = repository.create_batch(
            db, batch_no=f"etf_early_{uuid4().hex}", source_name=SSE_SOURCE, source_type="api",
            dataset="daily_bar", request_params={"raw_snapshot_id": receipts["sse"]["id"]},
        )
        rows = []
        for record in records:
            evidence = {"raw_snapshot_id": receipts["sse"]["id"],
                        "comparison_snapshots": [receipts["sina"]["id"], receipts["tencent"]["id"]]}
            reconciled = DailyBarRecord(
                SYMBOL, record.trade_date, "none", *(getattr(record, field) for field in FIELDS),
                raw_payload=evidence,
            )
            rows.append(_to_raw_daily_bar(
                batch_id=batch.id, source_name=SSE_SOURCE, source_type="api",
                source_priority=50, record=reconciled, security_type="etf",
            ))
        inserted = repository.add_daily_bars_if_changed(db, rows, content_index=(
            repository.load_daily_bar_content_index(
                db, source_name=SSE_SOURCE, start_date=START, end_date=END, adjust_type="none",
            )
        ))
        if inserted != len(rows):
            raise ValueError("early normalized rows already exist outside this publication")
        repository.finish_batch(db, batch, status="success", row_count=len(rows),
                                accepted_count=len(rows), rejected_count=0)
        db.flush()
        build = DailyBarMarketBuildService().build_from_raw(
            db, symbols=[SYMBOL], start_date=START, end_date=END, adjust_type="none",
            source_name=SSE_SOURCE, commit=False,
        )
        if build.trusted_count != len(days):
            raise ValueError(f"quality builder accepted only {build.trusted_count} early days")
        actions.add_many(db, [
            CorporateAction(
                symbol=SYMBOL, action_type="cash_dividend", record_date=date.fromisoformat(record),
                ex_date=date.fromisoformat(ex), payment_date=date.fromisoformat(pay),
                cash_dividend=Decimal(cash), source_name="510300_fund_notice_reconciled",
                source_event_id=digest, raw_payload={
                    "raw_snapshot_id": receipts[announced]["id"], "disclosed_on": announced,
                },
            ) for announced, record, ex, pay, cash, _, digest in DIVIDENDS
        ])
        db.flush()
        original_market, market_count = market.list_by_symbol(db, **market_params)
    evidence_rows = {
        row.id: row for row in db.scalars(select(RawDailyBar).where(
            RawDailyBar.id.in_([row.selected_raw_id for row in original_market])
        ))
    }
    if market_count != len(records) or any(
        row.trade_date != expected.trade_date or row.source_name != SSE_SOURCE
        or row.quality_status != "trusted" or row.is_suspect or row.security_type != "etf"
        or (raw := evidence_rows.get(row.selected_raw_id)) is None
        or raw.source_name != SSE_SOURCE or raw.symbol != SYMBOL or raw.trade_date != row.trade_date
        or raw.security_type != "etf" or raw.adjust_type != "none"
        or raw.raw_payload.get("raw_snapshot_id") != receipts["sse"]["id"]
        or raw.raw_payload.get("comparison_snapshots") != [
            receipts["sina"]["id"], receipts["tencent"]["id"],
        ]
        or any(
            getattr(row, key) != getattr(expected, key)
            or getattr(raw, key) != getattr(expected, key) for key in FIELDS
        )
        for row, expected in zip(original_market, records, strict=True)
    ):
        raise ValueError("early trusted ETF publication differs from its exchange evidence")
    return {"trusted_bars": market_count, "cash_distributions": len(DIVIDENDS),
            "reused": bool(existing_days)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args()
    days = exchange_days()
    with ThreadPoolExecutor(max_workers=7) as pool:
        sse_task = pool.submit(_sse_history)
        sina_task = pool.submit(_sina_history)
        tencent_task = pool.submit(partial(tencent, start=START, end=END))
        pdf_tasks = [pool.submit(_dividend_pdf, row) for row in DIVIDENDS]
        sse, sina, tencent_rows = sse_task.result(), sina_task.result(), tencent_task.result()
        pdfs = [task.result() for task in pdf_tasks]
    report = {"status": "quote_probe", "sessions": len(days), "calendar_sha256": CALENDAR_SHA,
              "verified_pdfs": len(pdfs)}
    if args.publish:
        from app.database.session import SessionLocal

        with duckdb_write_lock(timeout_seconds=10), SessionLocal() as db:
            receipts = {
                "sse": _archive(db, SSE_SOURCE, SSE_BAR_URL, sse),
                "sina": _archive(db, "sina_early_quote_reference", SINA_URL, sina),
                "tencent": _archive(db, "tencent_early_quote_reference", TENCENT_URL, tencent_rows),
                "calendar": _archive(db, CALENDAR_SOURCE, CALENDAR_URLS[0], [
                    {"references": CALENDAR_URLS, "open_dates_sha256": CALENDAR_SHA,
                     "sessions": len(days), "partial_sessions": ["2016-01-04", "2016-01-07"]},
                ]),
            }
            receipts.update({
                item["announced_date"]: _archive(
                    db, "issuer_disclosure", item["bytes_source_url"], [item],
                ) for item in pdfs
            })
            db.commit()
            records, differences = validate_prices(sse, sina, tencent_rows, days)
            report.update(status="market_published", raw_receipts=receipts)
            report.update(_publish(db, days, records, receipts))
            db.commit()
    else:
        _, differences = validate_prices(sse, sina, tencent_rows, days)
    report["quote_disagreements"] = differences
    print(json.dumps(report, default=str, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
