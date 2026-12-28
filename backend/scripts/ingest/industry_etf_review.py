"""Validate reviewed historical observations before building a transient market."""

import re
from base64 import b64decode
from datetime import date
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from unicodedata import normalize

from pypdf import PdfReader

from app.data_sources import DailyBarRecord
from scripts.ingest.collect_510300_research_evidence import exact_prices
from scripts.ingest.industry_etf_contract import (
    CASH,
    CHANGES,
    LISTINGS,
    PDF_SHA256,
    START,
    Event,
)
from scripts.ingest.industry_etf_sources import NOTICES, SINA, SSE, documents
from scripts.ingest.review_510300_cash_distribution import PDF_DATE

# Whole-yuan exchange turnover on the two flat-price sessions. Keep the original amount.
ROUNDING = {
    ("512480.SH", date(2024, 10, 8)): Decimal("0.037"),
    ("512880.SH", date(2024, 10, 8)): Decimal("0.122"),
}


def _pdf(packet, url, *, first_only=False):
    rows = packet.payload["rows"]
    if len(rows) != 1 or packet.payload["endpoint"] != url:
        raise ValueError("incorrect fund PDF identity")
    content = b64decode(rows[0], validate=True)
    checksum = sha256(content).hexdigest()
    if checksum != PDF_SHA256[packet.source]:
        raise ValueError("fund document changed")
    pdf = PdfReader(BytesIO(content), strict=True)
    if pdf.is_encrypted or not 1 <= len(pdf.pages) <= (12 if first_only else 8):
        raise ValueError("unexpected fund document structure")
    pages = pdf.pages[:1] if first_only else pdf.pages
    plain = normalize("NFKC", "".join(p.extract_text() for p in pages))
    return re.sub(r"\s+", "", plain), checksum


def _cn(d):
    return f"{d.year}年{d.month}月{d.day}日"


def _listing(symbol, text):
    listed, name = LISTINGS[symbol]
    day = date.fromisoformat(listed)
    dates = re.findall(
        r"上市(?:日期|时间)(?:\(若有\))?(?:上海证券交易所/?)?"
        r"(\d{4})[年-](\d{1,2})[月-](\d{1,2})", text,
    )
    if (
        f"基金代码{symbol[:6]}" not in text or f"基金简称{name}基金代码" not in text
        or "交易型开放式指数证券投资基金" not in text or "上海证券交易所" not in text
        or "基金类型股票型交易币种人民币" not in text
        or [date(*map(int, d)) for d in dates] != [day] or day > START
    ):
        raise ValueError("unverified domestic industry ETF listing")
    return day, name


def _change(symbol, terms, plan, result, days):
    announcement, record, halt, first, ratio = terms
    announced, registered, ex = map(date.fromisoformat, (announcement, record, first))
    suspended = date.fromisoformat(halt) if halt else None
    effective = days[days.index(registered)+1:days.index(ex)]
    merge = Decimal(ratio) < 1
    marker = "合并比例为"+ratio if merge else "1:"+ratio
    for text in (plan, result):
        if (
            symbol[:6] not in text or marker not in text or _cn(registered) not in text
            or "权益登记日" not in text or (merge and "上进位" not in text)
        ):
            raise ValueError("unverified fund share terms")
    if (
        not announced < registered < ex or list(effective) != ([suspended] if suspended else [])
        or ("合并结果" if merge else "拆分结果") not in result
        or (suspended is None and "除权日:"+_cn(ex) not in plan)
        or (suspended is not None and (
            f"份额拆分日({_cn(suspended)})停牌" not in plan
            or _cn(ex)+"起恢复" not in result
        ))
    ):
        raise ValueError("unverified share change clock or suspension")
    return suspended


def disclosures(symbol, packets, days):
    directory = packets[NOTICES].payload["rows"]
    urls = documents(symbol, directory)
    sheets = [name for name in urls if name[7:15] not in {
        d for row in CHANGES.get(symbol, ()) for d in (row[0], row[3])
    } and name[7:15] not in {row[0] for row in CASH.get(symbol, ())}]
    sheet, = sheets
    text, listing_sha = _pdf(packets[sheet], urls[sheet], first_only=True)
    listed, name = _listing(symbol, text)
    docs = {
        stem[7:15]: _pdf(packets[stem], url) for stem, url in urls.items() if stem != sheet
    }
    events, suspended = [], set()
    for announced, record, ex, pay, amount in CASH.get(symbol, ()):
        body, checksum = docs[announced]
        a, b, c, d = map(date.fromisoformat, (announced, record, ex, pay))
        labels = ("公告送出日期:?", "权益登记日", "除息日", "现金红利发放日")
        for label, expected in zip(labels, (a, b, c, d), strict=True):
            found = {date(*map(int, m)) for m in re.findall(label+PDF_DATE, body)}
            if found != {expected}:
                raise ValueError("ambiguous ETF distribution date")
        cash = re.findall(r"本次分红方案\(单位:元/10份基金份额\)(\d+\.\d+)", body)
        if (
            not re.search(r"基金主代码"+symbol[:6]+r"(?!\d)", body) or not a <= b < c <= d
            or len(cash) != 1 or Decimal(cash[0])/10 != Decimal(amount)
            or days.index(c) != days.index(b)+1 or d not in days or Decimal(amount) <= 0
        ):
            raise ValueError("inconsistent fund cash event")
        events.append(Event(
            symbol, a, b, c, d, Decimal(amount), Decimal(1), "cash_dividend", "exact",
            checksum, checksum,
        ))
    for terms in CHANGES.get(symbol, ()):
        announcement, record, _, first, ratio = terms
        plan, plan_sha = docs[announcement]
        result, result_sha = docs[first]
        halt = _change(symbol, terms, plan, result, days)
        if halt:
            suspended.add(halt)
        merge = Decimal(ratio) < 1
        events.append(Event(
            symbol, date.fromisoformat(announcement), date.fromisoformat(record),
            date.fromisoformat(first), None, Decimal(), Decimal(ratio),
            "merge" if merge else "split", "ceiling" if merge else "exact",
            result_sha, plan_sha,
        ))
    if len({e.ex_date for e in events}) != len(events):
        raise ValueError("ambiguous industry ETF corporate action")
    return listed, name, listing_sha, events, suspended


def quotes(rows):
    if any(len(row) != 7 for row in rows):
        raise ValueError("unexpected ETF price fields")
    prices = exact_prices(rows, (1, 2, 3, 4))
    out = {}
    for day, row in zip(prices, rows, strict=True):
        volume, amount = map(Decimal, row[5:])
        if not all(n.is_finite() and 0 < n < 10**16 and n == int(n) for n in (volume, amount)):
            raise ValueError("invalid ETF volume or turnover")
        out[day] = (*prices[day], volume, amount)
    return out


def prices(symbol, packets, days, suspended):
    main, peer = (quotes(packets[source].payload["rows"]) for source in (SSE, SINA))
    expected = [day for day in days if day not in suspended]
    if (
        not suspended <= set(days) or list(main) != expected or list(peer) != expected
        or main != peer
    ):
        raise ValueError("different ETF trading days, prices, volume or turnover")
    for day, values in main.items():
        _, high, low, _, volume, amount = values
        if not low*volume <= amount <= high*volume and (
            low != high or low*volume-amount != ROUNDING.get((symbol, day))
        ):
            raise ValueError("ETF unit volume does not match whole-yuan turnover")
    return {
        source: tuple(DailyBarRecord(symbol, day, "none", *values)
                      for day, values in series.items())
        for source, series in ((SSE, main), (SINA, peer))
    }
