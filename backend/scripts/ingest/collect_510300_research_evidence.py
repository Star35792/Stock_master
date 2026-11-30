"""Capture a bounded, unadjusted 510300 ETF history for research reconciliation."""

from __future__ import annotations

import json
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.raw import RawVendorSnapshot
from app.repositories.market import TradingCalendarRepository
from app.repositories.raw import RawDailyBarImportRepository
from app.utils.duckdb_write_lock import duckdb_write_lock

SYMBOL = "510300.SH"
START, END = date(2016, 7, 25), date(2026, 11, 20)
SHANGHAI = ZoneInfo("Asia/Shanghai")
TICK = Decimal("0.001")
DATASET = "etf_510300_research_evidence"
TENCENT_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/510300.SS"
THS_URL = "https://d.10jqka.com.cn/v6/line/hs_510300/00/{year}.js"


def sina() -> list[list[str]]:
    import akshare as ak

    frame = ak.fund_etf_hist_sina(symbol="sh510300")
    if tuple(frame.columns[:7]) != ("date", "open", "high", "low", "close", "volume", "amount"):
        raise ValueError("unexpected Sina ETF fields")
    return [
        [str(row[0])[:10], *(str(value) for value in row[1:7])]
        for row in frame.itertuples(index=False, name=None)
        if str(START) <= str(row[0])[:10] <= str(END)
    ]


def tencent(*, start: date = START, end: date = END) -> list[list[str]]:
    rows = []
    with httpx.Client(timeout=15) as client:
        for year in range(start.year, end.year + 1):
            lo, hi = max(start, date(year, 1, 1)), min(end, date(year, 12, 31))
            response = client.get(
                TENCENT_URL, params={"param": f"sh510300,day,{lo},{hi},640,"}
            )
            response.raise_for_status()
            data = response.json()["data"]["sh510300"]
            # The no-adjustment response must explicitly use "day", never "qfqday".
            rows.extend(row for row in data["day"] if str(lo) <= row[0] <= str(hi))
    return rows


def dividend_dates() -> list[dict]:
    import akshare as ak

    frame = ak.fund_open_fund_info_em(symbol="510300", indicator="分红送配详情")
    return json.loads(frame.to_json(orient="records", date_format="iso", force_ascii=False))


def yahoo_for_conflicts(dates: set[date]) -> list[list[str]]:
    if not dates:
        return []
    begin = int(datetime.combine(min(dates), datetime.min.time(), SHANGHAI).timestamp())
    until = int(datetime.combine(
        max(dates) + timedelta(days=1), datetime.min.time(), SHANGHAI,
    ).timestamp())
    response = httpx.get(
        YAHOO_URL,
        params={"period1": begin, "period2": until, "interval": "1d"},
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=15,
    )
    response.raise_for_status()
    series = response.json(parse_float=str)["chart"]["result"][0]
    if series["meta"]["symbol"] != "510300.SS" or series["meta"]["currency"] != "CNY":
        raise ValueError("Yahoo ETF identity or currency does not match")
    columns = series["indicators"]["quote"][0]
    output = []
    for index, timestamp in enumerate(series["timestamp"]):
        day = datetime.fromtimestamp(timestamp, SHANGHAI).date()
        if day in dates:
            prices = [columns[key][index] for key in ("open", "high", "low", "close")]
            output.append([str(day), *prices])
    return output


def ths_for_conflicts(dates: set[date]) -> list[list[str]]:
    output = []
    with httpx.Client(timeout=15) as client:
        for year in sorted({day.year for day in dates}):
            response = client.get(
                THS_URL.format(year=year),
                headers={"Referer": "https://stockpage.10jqka.com.cn/510300/"},
            )
            response.raise_for_status()
            envelope = response.text.strip()
            prefix = f"quotebridge_v6_line_hs_510300_00_{year}("
            if not envelope.startswith(prefix) or not envelope.endswith(")"):
                raise ValueError("unexpected THS ETF unadjusted series envelope")
            for record in json.loads(envelope[len(prefix):-1])["data"].split(";"):
                row = record.split(",")
                day = date.fromisoformat(row[0])
                if day in dates:
                    output.append([str(day), *row[1:]])
    return output


def exact_prices(
    rows: Iterable[list[str]], indexes: tuple[int, ...], *, float_tolerance: Decimal = Decimal(0),
) -> dict[date, tuple[Decimal, ...]]:
    result = {}
    for row in rows:
        day = date.fromisoformat(row[0])
        if day in result:
            raise ValueError(f"duplicate ETF session {day}")
        prices = tuple(Decimal(str(row[index])) for index in indexes)
        if any(not price.is_finite() or price <= 0 for price in prices):
            raise ValueError(f"nonpositive or nonfinite ETF price on {day}")
        rounded = tuple(price.quantize(TICK) for price in prices)
        if any(abs(p - q) > float_tolerance for p, q in zip(prices, rounded, strict=True)):
            raise ValueError(f"price is off the ETF tick on {day}")
        open_, high, low, close = rounded
        if low > min(open_, close) or high < max(open_, close):
            raise ValueError(f"inconsistent ETF OHLC on {day}")
        result[day] = rounded
    return result


def store(
    db: Session, source: str, endpoint: str, rows: list,
    *, dataset: str = DATASET, start: date = START, end: date = END, symbol: str = SYMBOL,
    batch_prefix: str = "etf510300",
) -> dict:
    content = {"symbol": symbol, "start": str(start), "end": str(end),
               "endpoint": endpoint, "rows": rows}
    encoded = canonical_evidence(content)
    if len(rows) > 3000 or len(encoded) > 1_000_000:
        raise ValueError("evidence acquisition exceeded its bounded scope")
    digest = sha256(encoded).hexdigest()
    existing = db.scalar(select(RawVendorSnapshot).where(
        RawVendorSnapshot.source_name == source, RawVendorSnapshot.dataset == dataset,
        RawVendorSnapshot.row_hash == digest,
    ))
    if existing is not None:
        return {"id": existing.id, "batch_id": existing.batch_id, "sha256": digest,
                "rows": len(rows), "unchanged": True}
    stamp = datetime.now(UTC)
    repository = RawDailyBarImportRepository()
    batch = repository.create_batch(
        db, batch_no=f"{batch_prefix}_{stamp:%Y%m%d%H%M%S}_{uuid4().hex[:8]}",
        source_name=source, source_type="api", dataset=dataset,
        request_params={
            "symbol": symbol, "endpoint": endpoint, "scope": "raw_only",
            "observed_at_utc": stamp.isoformat(), "response_sha256": digest,
        },
    )
    snapshot = RawVendorSnapshot(
        batch_id=batch.id, source_name=source, dataset=dataset,
        snapshot_date=stamp.astimezone(SHANGHAI).date(), raw_payload=content, row_hash=digest,
    )
    db.add(snapshot)
    repository.finish_batch(
        db, batch, status="success", row_count=len(rows),
        accepted_count=len(rows), rejected_count=0,
    )
    db.flush()
    return {"id": snapshot.id, "batch_id": batch.id, "sha256": digest,
            "rows": len(rows), "unchanged": False}


def canonical_evidence(content: dict) -> bytes:
    return json.dumps(
        content, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode()


def main() -> None:
    from app.database.session import SessionLocal

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(fetch) for fetch in (sina, tencent, dividend_dates)]
        sina_rows, tencent_rows, dividends = (future.result() for future in futures)
    # Save both vendor versions even if a later comparison finds a discrepancy.
    with duckdb_write_lock(timeout_seconds=10), SessionLocal() as db:
        stored = {
            "sina": store(db, "sina_via_akshare", "fund_etf_hist_sina", sina_rows),
            "tencent": store(db, "tencent", TENCENT_URL, tencent_rows),
            "dividend_dates": store(
                db, "eastmoney_via_akshare", "fundf10.eastmoney.com/fhsp_510300.html", dividends,
            ),
        }
        expected = set(TradingCalendarRepository().list_open_dates(
            db, exchange="SH", start_date=START, end_date=END,
        ))
        db.commit()
    left = exact_prices(sina_rows, (1, 2, 3, 4))
    right = exact_prices(tencent_rows, (1, 3, 4, 2))
    disagreements = {day for day in left.keys() & right.keys() if left[day] != right[day]}
    third_rows = yahoo_for_conflicts(disagreements)
    ths_rows = ths_for_conflicts(disagreements)
    if third_rows or ths_rows:
        with duckdb_write_lock(timeout_seconds=10), SessionLocal() as db:
            if third_rows:
                stored["third_source"] = store(db, "yahoo_finance", YAHOO_URL, third_rows)
            if ths_rows:
                stored["ths"] = store(db, "ths_etf_00", THS_URL, ths_rows)
            db.commit()
    third = exact_prices(third_rows, (1, 2, 3, 4), float_tolerance=Decimal("0.000001"))
    full_quote = exact_prices(ths_rows, (1, 2, 3, 4))
    print(json.dumps({
        "symbol": SYMBOL, "scope": "raw_only", "stored": stored, "open_dates": len(expected),
        "sina_missing": sorted(expected - left.keys()),
        "tencent_missing": sorted(expected - right.keys()),
        "unexpected_dates": sorted((left.keys() | right.keys()) - expected),
        "disagreements": [
            {"date": day, "sina": left[day], "tencent": right[day], "third": third.get(day),
             "full_quote": full_quote.get(day)}
            for day in sorted(disagreements)
        ],
    }, default=str, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
