"""Verify and optionally publish one bounded window of 518880 exchange prices."""

from __future__ import annotations

import argparse
import json
import re
from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from uuid import uuid4

import duckdb
from pypdf import PdfReader
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.data_sources import DailyBarRecord, SecurityRecord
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
from scripts.ingest.advance_510300_research_market import (
    PRICE_FIELDS,
    SSE_PAGE,
    SSE_URL,
    _body,
)
from scripts.ingest.collect_510300_research_evidence import canonical_evidence, exact_prices, store
from scripts.ingest.review_510300_cash_distribution import issuer_text

CODE, SYMBOL = "518880", "518880.SH"
START, END, SESSIONS = date(2013, 7, 29), date(2026, 11, 20), 3237
SOURCE = "sse_518880_reconciled"
DATASET = "etf_518880_research_evidence"
BAR_URL = f"https://yunhq.sse.com.cn:32042/v1/sh1/dayk/{CODE}"
SINA_URL = f"https://finance.sina.com.cn/realstock/company/sh{CODE}/hisdata_klc2/klc_kl.js"
INTERIM_REPORT_URL = (
    "https://www.sse.com.cn/disclosure/fund/announcement/c/new/2026-08-31/"
    "518880_20260831_BLZG.pdf"
)
LISTING_URL = (
    "https://www.sse.com.cn/disclosure/fund/announcement/c/new/2026-03-17/"
    "518880_20260317_QR4M.pdf"
)
MATERIAL = re.compile(
    "分红|分配|分派|除权|除息|折算|拆分|合并|停牌|复牌|终止上市|清算"
)
PACKET_SIZE = 1800


@dataclass(frozen=True)
class ReviewedHistory:
    bars: list[DailyBarRecord]
    packets: list[tuple[str, str, list]]
    digest: str


def exchange_prices() -> list[list]:
    rows = []
    for begin in range(0, SESSIONS, 200):
        end = min(begin + 200, SESSIONS)
        payload = json.loads(_body(BAR_URL, params={
            "select": "date,open,high,low,close,volume,amount",
            "begin": begin, "end": end, "period": "day",
        }))
        batch = payload["kline"]
        if (
            str(payload["code"]) != CODE or payload["total"] < SESSIONS
            or (payload["begin"], payload["end"]) != (begin, end)
            or len(batch) != end - begin
        ):
            raise ValueError(f"incomplete {SYMBOL} exchange price page at offset {begin}")
        rows.extend([date.fromisoformat(str(row[0])).isoformat(), *row[1:]] for row in batch)
    return rows


def peer_prices() -> list[list]:
    from akshare.fund.fund_etf_sina import hk_js_decode, py_mini_racer

    body = _body(SINA_URL).decode("ascii")
    match = re.match(r'^\s*var\s+KLC_K2_sh518880\s*=\s*"([A-Za-z0-9+/=]+)"\s*;', body)
    if match is None:
        raise ValueError(f"unexpected peer price envelope for {SYMBOL}")
    with py_mini_racer.MiniRacer() as decoder:
        decoder.eval(hk_js_decode)
        rows = decoder.call("d", match[1])
    if not isinstance(rows, list) or len(rows) > 5000:
        raise ValueError(f"invalid decoded peer history for {SYMBOL}")
    return [
        [row["date"][:10], *(row[field] for field in PRICE_FIELDS)]
        for row in rows if str(START) <= row["date"][:10] <= str(END)
    ]


def exchange_notices(year: int) -> list[dict]:
    start, end = max(START, date(year, 1, 1)), min(END, date(year, 12, 31))
    notices = []
    expected_total = None
    for page in range(1, 13):
        payload = json.loads(_body(SSE_URL, referer=SSE_PAGE, params={
            "sqlId": "COMMON_PL_JJXX_JJGG_NEW_L", "type": "inParams", "SECURITY_CODE": CODE,
            "START_DATE": str(start), "END_DATE": str(end), "DATE_DESC": 1,
            "isPagination": "true", "pageHelp.pageSize": 25, "pageHelp.pageNo": page,
            "pageHelp.beginPage": page, "pageHelp.endPage": page, "pageHelp.cacheSize": 1,
        }))
        info, batch = payload["pageHelp"], payload["result"]
        total = info["total"]
        if expected_total is None:
            expected_total = total
        if (
            payload["actionErrors"] or payload["fieldErrors"] or total != expected_total
            or info["pageNo"] != page or info["pageSize"] != 25
            or info["pageCount"] != (total + 24) // 25 or batch != info["data"]
            or len(batch) != min(25, total - len(notices))
            or any(
                row["SECURITY_CODE"] != CODE or not str(start) <= row["SSEDATE"] <= str(end)
                for row in batch
            )
        ):
            raise ValueError(f"incomplete {SYMBOL} exchange notice archive in {year}")
        notices.extend(batch)
        if len(notices) == total:
            if len({(row["SSEDATE"], row["URL"]) for row in notices}) != total:
                raise ValueError(f"duplicate {SYMBOL} notices in {year}")
            return notices
    raise ValueError(f"notice pagination limit reached for {SYMBOL} in {year}")


def issuer_actions() -> list[dict]:
    content = _body(INTERIM_REPORT_URL, byte_limit=2_000_000)
    report = PdfReader(BytesIO(content), strict=True)
    if report.is_encrypted or len(report.pages) != 45:
        raise ValueError(f"unexpected interim report for {SYMBOL}")
    checks = {
        5: ("基金主代码518880",),
        12: ("本报告期不进行收益分配",),
        18: ("2013年7月24日", "基金份额折算日"),
        19: ("折算比例为0.37761358",),
        30: ("6.4.11利润分配情况无",),
    }
    for page, phrases in checks.items():
        excerpt = re.sub(r"\s+", "", report.pages[page - 1].extract_text())
        if not all(phrase in excerpt for phrase in phrases):
            raise ValueError(f"interim report on page {page} disagrees with the reviewed facts")
    return [{"pdf_sha256": sha256(content).hexdigest(), "bytes": len(content),
             "checked_pages": {str(page): list(phrases) for page, phrases in checks.items()}}]


def review(days: list[date]) -> ReviewedHistory:
    if len(days) != SESSIONS or days != sorted(set(days)) or (days[0], days[-1]) != (START, END):
        raise ValueError(f"wrong calendar for the frozen {SYMBOL} window")
    with ThreadPoolExecutor(max_workers=5) as pool:
        exchange = pool.submit(exchange_prices)
        peer = pool.submit(peer_prices)
        actions = pool.submit(issuer_actions)
        reference = pool.submit(_body, LISTING_URL, byte_limit=512_000)
        notices = [
            row for publication_year in pool.map(exchange_notices, range(START.year, END.year + 1))
            for row in publication_year
        ]
        official_rows, peer_rows = exchange.result(), peer.result()
        issuer_history = actions.result()
        listing = reference.result()
    if any(MATERIAL.search(row["TITLE"]) for row in notices):
        raise ValueError(f"a material {SYMBOL} announcement requires event review")
    listing_text = re.sub(r"\s+", "", issuer_text(listing))
    if CODE not in listing_text or not re.search(
        r"上市交易所及上市日期上海证券交易所2013[年-]0?7[月-]29", listing_text,
    ):
        raise ValueError(f"issuer listing evidence differs for {SYMBOL}")
    prices = exact_prices(official_rows, (1, 2, 3, 4))
    if list(prices) != days or exact_prices(peer_rows, (1, 2, 3, 4)) != prices:
        raise ValueError(f"calendar or OHLC corroboration failed for {SYMBOL}")
    peer_rows.sort(key=lambda row: row[0])
    bars = []
    for day, row in zip(days, official_rows, strict=True):
        opened, high, low, close = prices[day]
        volume, amount = (Decimal(str(value)) for value in row[5:])
        if not (volume > 0 and amount > 0 and low <= amount / volume <= high):
            raise ValueError(f"invalid official volume or turnover for {SYMBOL} on {day}")
        bars.append(DailyBarRecord(SYMBOL, day, "none", opened, high, low, close, volume, amount))
    sources = (("exchange", BAR_URL, official_rows), ("peer", SINA_URL, peer_rows))
    packets = [
        (f"518880_{name}_{offset // PACKET_SIZE + 1}", endpoint, rows[offset:offset + PACKET_SIZE])
        for name, endpoint, rows in sources
        for offset in range(0, len(rows), PACKET_SIZE)
    ]
    packets.extend([
        ("518880_notices", SSE_URL, notices),
        ("518880_issuer_actions", INTERIM_REPORT_URL, issuer_history),
        ("518880_listing", LISTING_URL, [{
            "pdf_sha256": sha256(listing).hexdigest(),
            "pdf_base64": b64encode(listing).decode("ascii"),
            "list_date": str(START),
        }]),
    ])
    digest = sha256(canonical_evidence({"packets": packets})).hexdigest()
    return ReviewedHistory(bars, packets, digest)


def _verify_market(db: Session, market_rows: list, history: ReviewedHistory, lineage: dict) -> None:
    raw_rows = {
        row.id: row for row in db.scalars(select(RawDailyBar).where(
            RawDailyBar.symbol == SYMBOL, RawDailyBar.source_name == SOURCE,
            RawDailyBar.trade_date.between(START, END), RawDailyBar.adjust_type == "none",
        ))
    }
    for market, expected in zip(sorted(market_rows, key=lambda row: row.trade_date),
                                 history.bars, strict=True):
        raw = raw_rows.get(market.selected_raw_id)
        if (
            (market.trade_date, market.security_type, market.source_name, market.quality_status)
            != (expected.trade_date, "etf", SOURCE, "trusted")
            or market.is_suspect or market.is_suspended or raw is None
            or raw.trade_date != expected.trade_date or raw.security_type != "etf"
            or raw.raw_payload != lineage[expected.trade_date]
            or any(
                getattr(market, key) != getattr(expected, key)
                or getattr(raw, key) != getattr(expected, key) for key in PRICE_FIELDS
            )
        ):
            raise ValueError(f"unverified market lineage for {SYMBOL} on {expected.trade_date}")


def publish(db: Session, history: ReviewedHistory) -> dict:
    days = TradingCalendarRepository().list_open_dates(db, exchange="SH", start_date=START,
                                                       end_date=END)
    if days != [row.trade_date for row in history.bars]:
        raise ValueError("Shanghai calendar changed after the evidence review")
    securities = SecurityRepository()
    security = securities.get_by_symbol(db, symbol=SYMBOL)
    if security is not None and (
        security.exchange, security.currency, security.security_type, security.list_date
    ) != ("SH", "CNY", "etf", START):
        raise ValueError(f"conflicting security identity for {SYMBOL}")
    if CorporateActionRepository().list_for_symbols_date_range(
        db, symbols={SYMBOL}, start_date=START, end_date=END,
    ):
        raise ValueError(f"unexpected in-window market corporate actions for {SYMBOL}")
    market = DailyBarRepository()
    params = dict(symbol=SYMBOL, adjust_type="none", start_date=START, end_date=END,
                  quality_status=None, limit=SESSIONS)
    prior, count = market.list_by_symbol(db, **params)
    if count not in (0, SESSIONS):
        raise ValueError(f"existing {SYMBOL} market series is incomplete")
    evidence = {
        name: store(db, name, url, rows, dataset=DATASET, start=START, end=END,
                    symbol=SYMBOL, batch_prefix="etf518880")
        for name, url, rows in history.packets
    }
    db.commit()
    lineage = {
        day: {
            "sse_snapshot_id": evidence[f"518880_exchange_{offset // PACKET_SIZE + 1}"]["id"],
            "peer_snapshot_id": evidence[f"518880_peer_{offset // PACKET_SIZE + 1}"]["id"],
            "source_sha256": history.digest,
        }
        for offset, day in enumerate(days)
    }
    if count == SESSIONS:
        _verify_market(db, prior, history, lineage)
        return {"market_status": "reused", "evidence": evidence}
    if security is None:
        securities.upsert_many(db, records=[
            SecurityRecord(SYMBOL, SYMBOL, "华安黄金ETF", "etf", "SH", "CNY", START),
        ], source_name=f"sse_518880_listing:{evidence['518880_listing']['id']}")
    repository = RawDailyBarImportRepository()
    batch = repository.create_batch(db, batch_no=f"etf518880_{uuid4().hex}",
                                    source_name=SOURCE, source_type="api", dataset="daily_bar",
                                    request_params={"source_sha256": history.digest})
    entries = [
        _to_raw_daily_bar(
            batch_id=batch.id, source_name=SOURCE, source_type="api", source_priority=50,
            security_type="etf", record=DailyBarRecord(
                SYMBOL, row.trade_date, "none", *(getattr(row, field) for field in PRICE_FIELDS),
                raw_payload=lineage[row.trade_date],
            ),
        )
        for row in history.bars
    ]
    index = repository.load_daily_bar_content_index(
        db, source_name=SOURCE, start_date=START, end_date=END, adjust_type="none",
    )
    if repository.add_daily_bars_if_changed(db, entries, content_index=index) != SESSIONS:
        raise ValueError(f"existing {SYMBOL} normalized facts lack this market publication")
    repository.finish_batch(db, batch, status="success", row_count=SESSIONS,
                            accepted_count=SESSIONS, rejected_count=0)
    db.flush()
    result = DailyBarMarketBuildService().build_from_raw(
        db, symbols=[SYMBOL], start_date=START, end_date=END, source_name=SOURCE,
        adjust_type="none", commit=False,
    )
    if result.trusted_count != SESSIONS:
        raise ValueError(f"quality gate accepted only {result.trusted_count} {SYMBOL} sessions")
    published, _ = market.list_by_symbol(db, **params)
    _verify_market(db, published, history, lineage)
    db.commit()
    return {"market_status": "published", "normalized_batch_id": batch.id, "evidence": evidence}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args()
    with duckdb.connect("data/stock_master.duckdb", read_only=True) as connection:
        days = [
            row[0] for row in connection.execute(
                """SELECT trade_date FROM market.trading_calendar
                   WHERE exchange='SH' AND is_open AND trade_date BETWEEN ? AND ?
                   ORDER BY trade_date""", [START, END],
            ).fetchall()
        ]
    history = review(days)
    report = {"symbol": SYMBOL, "verified_sessions": len(history.bars), "sha256": history.digest,
              "packets": {name: len(rows) for name, _, rows in history.packets}}
    if args.publish:
        from app.database.session import SessionLocal

        with duckdb_write_lock(timeout_seconds=10), SessionLocal() as db:
            report.update(publish(db, history))
    print(json.dumps(report, ensure_ascii=False, default=str, indent=2))


if __name__ == "__main__":
    main()
