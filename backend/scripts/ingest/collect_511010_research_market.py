"""Archive and publish the independently checked 511010 historical research window."""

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
from unicodedata import normalize
from uuid import uuid4

import duckdb
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.data_sources import DailyBarRecord, SecurityRecord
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
from scripts.ingest.advance_510300_research_market import SSE_PAGE, SSE_URL, _body
from scripts.ingest.collect_510300_research_evidence import (
    TENCENT_URL,
    canonical_evidence,
    exact_prices,
    store,
)
from scripts.ingest.review_510300_cash_distribution import PDF_DATE, SSE_HOST, issuer_text

CODE, SYMBOL = "511010", "511010.SH"
START, END, SESSIONS = date(2013, 3, 25), date(2026, 11, 20), 3319
DATASET = "etf_511010_research_evidence"
SSE_SOURCE = "sse_511010_reconciled"
SSE_BAR_URL = f"https://yunhq.sse.com.cn:32042/v1/sh1/dayk/{CODE}"
SINA_URL = f"https://finance.sina.com.cn/realstock/company/sh{CODE}/hisdata_klc2/klc_kl.js"
PEER_DIVIDEND_URL = f"https://fundf10.eastmoney.com/fhsp_{CODE}.html"
REFERENCE_URL = f"{SSE_HOST}/disclosure/fund/announcement/c/new/2026-03-19/511010_20260319_W8OE.pdf"
FIELDS = ("open", "high", "low", "close", "volume", "amount")
MATERIAL = re.compile(
    "分红|收益分配|利润分配|收益分派|除权|除息|折算|拆分|合并|停牌|复牌|终止上市|清算"
)
PDF_PATH = re.compile(
    r"/disclosure/fund/announcement/c/(?:new/)?[0-9-]+/511010_[0-9]{8}_[A-Za-z0-9_-]+\.pdf"
)


@dataclass(frozen=True)
class ReviewedHistory:
    packets: list[tuple[str, str, list]]
    bars: list[DailyBarRecord]
    dividends: list[dict]
    peer_days: list[date]
    source_sha256: str


def official_rows() -> list[list]:
    rows = []
    for begin in range(0, SESSIONS, 200):
        end = min(begin + 200, SESSIONS)
        payload = json.loads(_body(SSE_BAR_URL, params={
            "select": "date,open,high,low,close,volume,amount", "begin": begin,
            "end": end, "period": "day",
        }))
        batch = payload["kline"]
        if (
            str(payload["code"]) != CODE or payload["total"] < SESSIONS
            or payload["begin"] != begin or payload["end"] != end or len(batch) != end - begin
        ):
            raise ValueError("incomplete or wrong official 511010 price page")
        rows.extend(batch)
    return rows


def sina_rows() -> list[dict]:
    from akshare.fund.fund_etf_sina import hk_js_decode, py_mini_racer

    body = _body(SINA_URL).decode("ascii")
    match = re.match(r'^\s*var\s+KLC_K2_sh511010\s*=\s*"([A-Za-z0-9+/=]+)"\s*;', body)
    if not match:
        raise ValueError("unexpected Sina 511010 history envelope")
    with py_mini_racer.MiniRacer() as decoder:
        decoder.eval(hk_js_decode)
        rows = decoder.call("d", match[1])
    if not isinstance(rows, list) or len(rows) > 5000:
        raise ValueError("unexpected Sina 511010 day list")
    return [row for row in rows if str(START) <= row["date"][:10] <= str(END)]


def tencent_row(day: date) -> list:
    payload = json.loads(_body(TENCENT_URL, params={"param": f"sh{CODE},day,{day},{day},1,"}))
    instrument = payload["data"][f"sh{CODE}"]
    rows = instrument["day"]
    if payload["code"] or len(rows) != 1 or rows[0][0] != str(day):
        raise ValueError(f"Tencent lacks an unadjusted day for {SYMBOL} on {day}")
    return rows[0]


def announcement_rows(year: int) -> list[dict]:
    rows = []
    start, end = max(START, date(year, 1, 1)), min(END, date(year, 12, 31))
    total = None
    for page in range(1, 5):
        params = {
            "sqlId": "COMMON_PL_JJXX_JJGG_NEW_L", "type": "inParams", "SECURITY_CODE": CODE,
            "START_DATE": str(start), "END_DATE": str(end), "DATE_DESC": 1,
            "isPagination": "true", "pageHelp.pageSize": 25, "pageHelp.pageNo": page,
            "pageHelp.beginPage": page, "pageHelp.endPage": page, "pageHelp.cacheSize": 1,
        }
        payload = json.loads(_body(SSE_URL, params=params, referer=SSE_PAGE))
        info, batch = payload["pageHelp"], payload["result"]
        count = info["total"]
        total = count if total is None else total
        if (
            payload["actionErrors"] or payload["fieldErrors"] or info["pageNo"] != page
            or info["pageSize"] != 25 or info["pageCount"] != (count + 24) // 25
            or count != total or batch != info["data"] or len(batch) != min(25, total - len(rows))
            or any(row["SECURITY_CODE"] != CODE or not str(start) <= row["SSEDATE"] <= str(end)
                   for row in batch)
        ):
            raise ValueError(f"incomplete SSE 511010 announcement window for {year}")
        rows.extend(batch)
        if len(rows) == total:
            return rows
    raise ValueError(f"SSE announcement bound reached for {year}")


def eastmoney_rows() -> list[dict]:
    import pandas as pd

    body = _body(PEER_DIVIDEND_URL, referer=PEER_DIVIDEND_URL)
    expected = {"权益登记日", "除息日", "分红发放日", "每10份分红"}
    tables = [table for table in pd.read_html(BytesIO(body), encoding="utf-8")
              if expected <= set(table.columns)]
    if len(tables) != 1 or not 1 <= len(tables[0]) <= 200:
        raise ValueError("Eastmoney did not return one bounded 511010 distribution table")
    return json.loads(tables[0].to_json(orient="records", force_ascii=False))


def pdf_fields(text: str) -> tuple[str, str, str, str, Decimal]:
    clean = re.sub(r"\s+", "", normalize("NFKC", text))
    if not re.search(r"基金主代码511010(?!\d)", clean):
        raise ValueError("issuer PDF fund identity does not match 511010")
    fields = []
    for label in ("公告送出日期:?", "权益登记日", "除息日", "现金红利发放日"):
        dates = {date(*map(int, values)).isoformat()
                 for values in re.findall(label + PDF_DATE, clean)}
        if len(dates) != 1:
            raise ValueError(f"ambiguous issuer PDF date: {label}")
        fields.append(dates.pop())
    amount, = re.findall(r"本次分红方案\(单位:元/10份基金份额\)([0-9]+\.[0-9]+)", clean)
    return *fields, Decimal(amount) / 10


def official_distribution(row: dict) -> dict:
    path = row["URL"]
    if not PDF_PATH.fullmatch(path) or not re.search("分红|收益分配", row["TITLE"]):
        raise ValueError("unhandled material 511010 announcement")
    url = SSE_HOST + path
    pdf = _body(url, byte_limit=512_000)
    announced, record, ex, pay, amount = pdf_fields(issuer_text(pdf))
    if announced != row["SSEDATE"] or not announced <= record < ex <= pay or amount <= 0:
        raise ValueError("inconsistent official 511010 distribution")
    return {
        "announced_date": announced, "record_date": record, "ex_date": ex, "payment_date": pay,
        "cash_per_share": str(amount), "bytes_source_url": url,
        "pdf_sha256": sha256(pdf).hexdigest(), "pdf_base64": b64encode(pdf).decode("ascii"),
    }


def review(days: list[date]) -> ReviewedHistory:
    if len(days) != SESSIONS or (days[0], days[-1]) != (START, END):
        raise ValueError("the frozen Shanghai calendar is incomplete for 511010")
    with ThreadPoolExecutor(max_workers=6) as pool:
        exchange = pool.submit(official_rows)
        sina = pool.submit(sina_rows)
        peer_cash = pool.submit(eastmoney_rows)
        notices = [row for year_rows in pool.map(announcement_rows, range(START.year, END.year + 1))
                   for row in year_rows]
        official, peer = exchange.result(), sina.result()
        published_days = [date.fromisoformat(str(row[0])) for row in official]
        if published_days != days:
            raise ValueError("official 511010 price sessions differ from the trusted calendar")
        sse_prices = exact_prices(
            [[str(day), *r[1:]] for day, r in zip(days, official, strict=True)], (1, 2, 3, 4),
        )
        sina_prices = exact_prices(
            [[r["date"][:10], *(r[key] for key in FIELDS[:4])] for r in peer], (1, 2, 3, 4),
        )
        if not sina_prices.keys() <= sse_prices.keys():
            raise ValueError("Sina publishes dates outside the reviewed 511010 calendar")
        corroboration = [day for day in days if sse_prices[day] != sina_prices.get(day)]
        if len(corroboration) > 30:
            raise ValueError("secondary discrepancies exceed the reviewed 511010 scope")
        third = list(pool.map(tencent_row, corroboration))
        if exact_prices(third, (1, 3, 4, 2)) != {day: sse_prices[day] for day in corroboration}:
            raise ValueError("Tencent does not resolve all 511010 source differences")
        dividends = sorted(pool.map(official_distribution, [
            row for row in notices if MATERIAL.search(row["TITLE"])
        ]), key=lambda item: item["ex_date"])
        peer_distributions = peer_cash.result()

    comparison = []
    for item in peer_distributions:
        ex_date = item["除息日"][:10]
        if not str(START) <= ex_date <= str(END):
            continue
        amount, = re.findall(r"^每10份派现金([0-9.]+)元$", item["每10份分红"])
        comparison.append((ex_date, item["权益登记日"][:10], item["分红发放日"][:10],
                           Decimal(amount) / 10))
    stated = [(item["ex_date"], item["record_date"], item["payment_date"],
               Decimal(item["cash_per_share"])) for item in dividends]
    if stated != sorted(comparison) or len(stated) != 7 or any(
        date.fromisoformat(field) not in sse_prices for event in stated for field in event[:3]
    ):
        raise ValueError("official and independent 511010 cash distribution histories differ")

    records = []
    for day, raw in zip(days, official, strict=True):
        volume, turnover = map(lambda item: Decimal(str(item)), raw[5:])
        opened, high, low, close = sse_prices[day]
        if volume <= 0 or turnover <= 0 or not low <= turnover / volume <= high:
            raise ValueError(f"official 511010 session lacks verified traded units on {day}")
        records.append(DailyBarRecord(
            SYMBOL, day, "none", opened, high, low, close, volume, turnover,
        ))
    reference = _body(REFERENCE_URL, byte_limit=512_000)
    if not re.search(r"上市交易所及上市日期上海证券交易所2013-03-25",
                     re.sub(r"\s+", "", issuer_text(reference))):
        raise ValueError("the issuer product note does not confirm the 511010 listing identity")
    packets = [
        ("sse_511010_bars_1", SSE_BAR_URL, official[:1800]),
        ("sse_511010_bars_2", SSE_BAR_URL, official[1800:]),
        ("sina_511010_bars_1", SINA_URL, peer[:1800]),
        ("sina_511010_bars_2", SINA_URL, peer[1800:]),
        ("tencent_511010_disputes", TENCENT_URL, third),
        ("sse_511010_notices", SSE_URL, notices),
        ("eastmoney_511010_dividends", PEER_DIVIDEND_URL, peer_distributions),
        ("sse_511010_listing", REFERENCE_URL, [{"pdf_sha256": sha256(reference).hexdigest(),
          "pdf_base64": b64encode(reference).decode("ascii"), "list_date": str(START)}]),
        *((f"sse_511010_dividend_{item['ex_date']}", item["bytes_source_url"], [item])
          for item in dividends),
    ]
    digest = sha256(canonical_evidence({"packets": packets})).hexdigest()
    return ReviewedHistory(packets, records, dividends, corroboration, digest)


def publish(db: Session, history: ReviewedHistory) -> dict:
    days = TradingCalendarRepository().list_open_dates(db, exchange="SH", start_date=START,
                                                       end_date=END)
    if days != [record.trade_date for record in history.bars]:
        raise ValueError("Shanghai calendar changed after 511010 source verification")
    evidence = {source: store(db, source, url, rows, dataset=DATASET, start=START, end=END,
                              symbol=SYMBOL) for source, url, rows in history.packets}
    db.commit()
    peer_evidence = {}
    for source, _, rows in history.packets:
        if source.startswith("sina_511010_bars"):
            peer_evidence.update({date.fromisoformat(row["date"][:10]): evidence[source]["id"]
                                  for row in rows})
        elif source == "tencent_511010_disputes":
            peer_evidence.update({date.fromisoformat(row[0]): evidence[source]["id"]
                                  for row in rows})
    lineage = {day: {
        "sse_snapshot_id": evidence[f"sse_511010_bars_{1 if offset < 1800 else 2}"]["id"],
        "peer_snapshot_id": peer_evidence[day], "source_sha256": history.source_sha256,
    } for offset, day in enumerate(days)}

    securities = SecurityRepository()
    actions = CorporateActionRepository()
    market = DailyBarRepository()
    prior_security = securities.get_by_symbol(db, symbol=SYMBOL)
    prior_bars, count = market.list_by_symbol(db, symbol=SYMBOL, adjust_type="none",
                                             start_date=START, end_date=END, quality_status=None,
                                             limit=3500)
    prior_actions = actions.list_for_symbols_date_range(db, symbols={SYMBOL}, start_date=START,
                                                       end_date=END)
    allocations = [CorporateAction(
        symbol=SYMBOL, ex_date=date.fromisoformat(item["ex_date"]), action_type="cash_dividend",
        record_date=date.fromisoformat(item["record_date"]),
        payment_date=date.fromisoformat(item["payment_date"]),
        cash_dividend=Decimal(item["cash_per_share"]), source_name=SSE_SOURCE,
        source_event_id=item["pdf_sha256"], raw_payload={
            "raw_snapshot_id": evidence[f"sse_511010_dividend_{item['ex_date']}"]["id"],
            "comparison_snapshot_id": evidence["eastmoney_511010_dividends"]["id"],
            "announcement_snapshot_id": evidence["sse_511010_notices"]["id"],
            "disclosed_on": item["announced_date"],
        },
    ) for item in history.dividends]
    action_keys = (
        "symbol", "ex_date", "action_type", "record_date", "payment_date", "cash_dividend",
        "source_name", "source_event_id", "raw_payload",
    )
    if prior_security is not None and (
        prior_security.exchange, prior_security.currency, prior_security.security_type,
        prior_security.list_date,
    ) != ("SH", "CNY", "etf", START):
        raise ValueError("existing 511010 master identity conflicts")
    if count or prior_actions:
        if count != SESSIONS or len(prior_actions) != len(allocations) or any(
            any(getattr(left, key) != getattr(right, key) for key in action_keys)
            for left, right in zip(prior_actions, allocations, strict=True)
        ):
            raise ValueError("existing 511010 market dataset or cash events differ")
        _verify_market(db, prior_bars, history, lineage)
        return {"market_status": "reused", "evidence": evidence}

    if prior_security is None:
        securities.upsert_many(db, records=[
            SecurityRecord(SYMBOL, SYMBOL, "国泰上证5年期国债ETF", "etf", "SH", "CNY", START),
        ], source_name=f"sse_511010_listing:{evidence['sse_511010_listing']['id']}")
    repository = RawDailyBarImportRepository()
    batch = repository.create_batch(db, batch_no=f"etf511010_{uuid4().hex}",
                                    source_name=SSE_SOURCE, source_type="api", dataset="daily_bar",
                                    request_params={"source_sha256": history.source_sha256})
    entries = []
    for record in history.bars:
        selected = DailyBarRecord(SYMBOL, record.trade_date, "none",
                                  *(getattr(record, key) for key in FIELDS),
                                  raw_payload=lineage[record.trade_date])
        entries.append(_to_raw_daily_bar(batch_id=batch.id, source_name=SSE_SOURCE,
                                        source_type="api", source_priority=50, record=selected,
                                        security_type="etf"))
    added = repository.add_daily_bars_if_changed(db, entries, content_index=(
        repository.load_daily_bar_content_index(db, source_name=SSE_SOURCE, start_date=START,
                                                 end_date=END, adjust_type="none")
    ))
    if added != SESSIONS:
        raise ValueError("normalized 511010 facts already exist outside the reviewed publication")
    repository.finish_batch(db, batch, status="success", row_count=added, accepted_count=added,
                            rejected_count=0)
    db.flush()
    result = DailyBarMarketBuildService().build_from_raw(db, symbols=[SYMBOL], start_date=START,
                                                        end_date=END, source_name=SSE_SOURCE,
                                                        adjust_type="none", commit=False)
    if result.trusted_count != SESSIONS:
        raise ValueError(f"the market builder accepted only {result.trusted_count} 511010 sessions")
    actions.add_many(db, allocations)
    db.flush()
    published, _ = market.list_by_symbol(db, symbol=SYMBOL, adjust_type="none",
                                        start_date=START, end_date=END, quality_status=None,
                                        limit=3500)
    _verify_market(db, published, history, lineage)
    db.commit()
    return {"market_status": "published", "evidence": evidence}


def _verify_market(db: Session, rows: list, history: ReviewedHistory, lineage: dict) -> None:
    originals = {row.id: row for row in db.scalars(select(RawDailyBar).where(
        RawDailyBar.symbol == SYMBOL, RawDailyBar.source_name == SSE_SOURCE,
        RawDailyBar.trade_date.between(START, END), RawDailyBar.adjust_type == "none",
    ))}
    for price, expected in zip(sorted(rows, key=lambda row: row.trade_date), history.bars,
                               strict=True):
        raw = originals.get(price.selected_raw_id)
        if (
            (price.trade_date, price.security_type, price.source_name, price.quality_status)
            != (expected.trade_date, "etf", SSE_SOURCE, "trusted")
            or price.is_suspect or raw is None or raw.trade_date != expected.trade_date
            or raw.security_type != "etf" or raw.raw_payload != lineage[expected.trade_date]
            or any(getattr(price, key) != getattr(expected, key) or
                   getattr(raw, key) != getattr(expected, key) for key in FIELDS)
        ):
            raise ValueError(f"published 511010 market row differs at {expected.trade_date}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args()
    with duckdb.connect("data/stock_master.duckdb", read_only=True) as connection:
        days = [row[0] for row in connection.execute(
            """SELECT trade_date FROM market.trading_calendar WHERE exchange = 'SH'
               AND is_open AND trade_date BETWEEN ? AND ? ORDER BY trade_date""", [START, END],
        ).fetchall()]
    history = review(days)
    report = {"symbol": SYMBOL, "verified_sessions": len(history.bars),
              "cash_distributions": len(history.dividends), "third_source_days": history.peer_days,
              "source_sha256": history.source_sha256}
    if args.publish:
        from app.database.session import SessionLocal

        with duckdb_write_lock(timeout_seconds=10), SessionLocal() as db:
            report.update(publish(db, history))
    print(json.dumps(report, default=str, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
