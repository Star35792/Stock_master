"""Fixed exchange, issuer and quote-source requests. No database access."""

import json
import re
import time
from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, date, datetime

import httpx

from scripts.ingest.advance_510300_research_market import PRICE_FIELDS, SSE_PAGE, SSE_URL, _body
from scripts.ingest.collect_510300_research_evidence import canonical_evidence
from scripts.ingest.industry_etf_contract import END, PDF_SHA256, START, SYMBOLS, digest
from scripts.ingest.review_510300_cash_distribution import SSE_HOST

SSE = "sse_dayk"
SINA = "sina_kl"
NOTICES = "sse_notices"
DATASET = "sh_industry_etf_evidence_v1"
MAX_BYTES = 20_000_000
MAX_PACKET = 1_000_000
MAX_ROWS = 3000
COUNT = 3*len(SYMBOLS) + len(PDF_SHA256)
PATH = re.compile(
    r"/disclosure/fund/announcement/c/(?:new/)?\d{4}-\d{2}-\d{2}/(\d{6}_\d{8}_\w+)\.pdf"
)
DAILY_PARAMS = {
    "select": "date,open,high,low,close,volume,amount", "begin": 0, "end": 5000, "period": "day",
}


@dataclass(frozen=True)
class Packet:
    source: str
    payload: dict
    observed_at: datetime

    @property
    def key(self):
        return self.payload["symbol"], self.source

    @property
    def sha256(self):
        return digest(self.payload)


def capture(symbol, source, url, params, rows):
    packet = Packet(source, {
        "symbol": symbol, "source": source, "start": str(START), "end": str(END),
        "endpoint": url, "params": params, "rows": rows,
    }, datetime.now(UTC))
    size(packet)
    return packet


def size(packet):
    n = len(canonical_evidence(packet.payload))
    rows = packet.payload["rows"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_ROWS or n > MAX_PACKET:
        raise ValueError("empty or oversized industry ETF packet")
    return n


def check_scope(packets):
    expected = {(s, source) for s in SYMBOLS for source in (SSE, SINA, NOTICES)}
    expected.update((name[:6]+".SH", name) for name in PDF_SHA256)
    if (
        len(packets) != COUNT or {p.key for p in packets} != expected
        or any(p.payload["source"] != p.source or p.payload["start"] != str(START)
               or p.payload["end"] != str(END) for p in packets)
        or sum(map(size, packets)) > MAX_BYTES
    ):
        raise ValueError("incomplete or oversized industry ETF scope")
    return digest(sorted([*p.key, p.sha256] for p in packets))


def _request(url, **kwargs):
    for attempt in range(3):
        try:
            return _body(url, **kwargs)
        except httpx.TransportError:
            if attempt == 2:
                raise
            time.sleep(1+attempt)


def exchange(symbol):
    code = symbol[:6]
    url = f"https://yunhq.sse.com.cn:32042/v1/sh1/dayk/{code}"
    body = json.loads(_request(url, params=DAILY_PARAMS, byte_limit=512_000), parse_float=str)
    quotes = body["kline"]
    if (
        str(body["code"]) != code or not 1 <= len(quotes) <= 5000
        or (body["begin"], body["end"], body["total"]) != (0, len(quotes), len(quotes))
    ):
        raise ValueError("unexpected Shanghai price response")
    rows = [
        [str(day), *map(str, row[1:])] for row in quotes
        if START <= (day := date.fromisoformat(str(row[0]))) <= END
    ]
    return capture(symbol, SSE, url, DAILY_PARAMS, rows)


def peer(symbol):
    from akshare.fund.fund_etf_sina import hk_js_decode, py_mini_racer

    code = symbol[:6]
    url = f"https://finance.sina.com.cn/realstock/company/sh{code}/hisdata_klc2/klc_kl.js"
    body = _request(url).decode("ascii")
    match = re.match(rf'^\s*var\s+KLC_K2_sh{code}\s*=\s*"([A-Za-z0-9+/=]+)"\s*;', body)
    if not match:
        raise ValueError("unexpected Sina instrument envelope")
    # Evaluate only the installed decoder. Never execute vendor-supplied scripts.
    with py_mini_racer.MiniRacer() as decoder:
        decoder.eval(hk_js_decode)
        decoded = decoder.call("d", match[1])
    if not isinstance(decoded, list) or not 1 <= len(decoded) <= 5000:
        raise ValueError("unexpected Sina history size")
    rows = [
        [r["date"][:10], *(str(r[k]) for k in PRICE_FIELDS)]
        for r in decoded if str(START) <= r["date"][:10] <= str(END)
    ]
    return capture(symbol, SINA, url, {}, rows)


def notices(symbol):
    rows, requests = [], []
    for year in range(START.year, END.year+1):
        first = str(max(START, date(year, 1, 1)))
        last = str(min(END, date(year, 12, 31)))
        params = {
            "sqlId": "COMMON_PL_JJXX_JJGG_NEW_L", "type": "inParams",
            "SECURITY_CODE": symbol[:6], "START_DATE": first, "END_DATE": last,
            "DATE_DESC": 1, "isPagination": "true", "pageHelp.pageSize": 100,
            "pageHelp.pageNo": 1, "pageHelp.beginPage": 1, "pageHelp.endPage": 1,
            "pageHelp.cacheSize": 1,
        }
        data = json.loads(_request(SSE_URL, referer=SSE_PAGE, params=params))
        page, records = data["pageHelp"], data["result"]
        if (
            data["actionErrors"] or data["fieldErrors"] or page["data"] != records
            or not 1 <= len(records) <= 100 or page["total"] != len(records)
            or (page["pageNo"], page["pageSize"], page["pageCount"]) != (1, 100, 1)
            or any(r["SECURITY_CODE"] != symbol[:6] or not first <= r["SSEDATE"] <= last
                   for r in records)
        ):
            raise ValueError(f"unverified exchange notice page {symbol} {year}")
        requests.append(params)
        rows.extend([r["SECURITY_CODE"], r["SSEDATE"], r["TITLE"], r["URL"]] for r in records)
    return capture(symbol, NOTICES, SSE_URL, requests, sorted(rows))


def documents(symbol, rows):
    required = {stem for stem in PDF_SHA256 if stem.startswith(symbol[:6]+"_")}
    found = {}
    for code, stamp, title, url in rows:
        match = PATH.fullmatch(url)
        if not match or (stem := match[1]) not in required:
            continue
        if (
            stem in found or code != symbol[:6] or stamp.replace("-", "") != stem[7:15]
            or not re.search("产品资料概要|实施基金份额|拆分结果|合并结果|分红公告", title)
        ):
            raise ValueError("inconsistent ETF notice identity")
        found[stem] = SSE_HOST + url
    if set(found) != required:
        raise ValueError("missing ETF notice")
    return found


def collect_symbol(symbol):
    listing = notices(symbol)
    packets = [listing, exchange(symbol), peer(symbol)]
    for name, url in documents(symbol, listing.payload["rows"]).items():
        pdf = _request(url, byte_limit=720_000)
        packets.append(capture(symbol, name, url, {}, [b64encode(pdf).decode("ascii")]))
    return packets


def collect():
    with ThreadPoolExecutor(max_workers=3) as pool:
        packets = [p for group in pool.map(collect_symbol, SYMBOLS) for p in group]
    return sorted(packets, key=lambda p: p.key)
