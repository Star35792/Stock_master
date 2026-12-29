"""Public A-share annual disclosure index, with no point-in-time inference."""

import json
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from unicodedata import normalize
from zoneinfo import ZoneInfo

import httpx

from app.data_sources import eastmoney_annual as strict_json

STOCKS = "https://www.cninfo.com.cn/new/data/szse_stock.json"
ARCHIVE = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
HOST = "https://static.cninfo.com.cn/"
FIRST = date(2017, 1, 1)
LAST = date(2026, 12, 28)
LIMIT = 2_000_000
PAGE = 60
CURRENT_PAGE = 30  # Larger requests can return only 30 of the declared total.
HEADERS = {
    "User-Agent": "Stock-Master/1.0 (annual-report evidence)",
    "Referer": "https://www.cninfo.com.cn/",
}
SH = ZoneInfo("Asia/Shanghai")
_REVISIONS = re.compile("更正|修订|更新|补充|修正|修改|调整|取消|更改|重述|撤回|作废|勘误")
_INDIRECT = re.compile("子公司|代为|参股|下属|关联方|提示性|英文|英语|境外|H股|附件")
_YEAR = re.compile(r"(?<![0-9])((?:19|20)[0-9]{2})年?(?:年度报告|年报|年度业绩公告)")
_ID = re.compile(r"[A-Za-z0-9_-]{4,32}")
_FILING = re.compile(r"[0-9]{6,18}")


class SourceError(ValueError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True, slots=True)
class Notice:
    symbol: str
    issuer: str
    article: str
    day: date
    title: str
    year: int | None
    kind: str
    path: str | None

    @property
    def url(self):
        if self.path is None or not _FILING.fullmatch(self.article) or (
            self.path != f"finalpage/{self.day}/{self.article}.PDF"
        ):
            raise SourceError("unverified_path")
        return HOST + self.path


def _decode(raw):
    if type(raw) is not str or not 0 < len(raw.encode()) <= LIMIT:
        raise SourceError("bad_length")
    doc = json.loads(
        raw, object_pairs_hook=strict_json._unique, parse_constant=strict_json._invalid_constant,
    )
    if not isinstance(doc, dict):
        raise SourceError("missing_envelope")
    return doc


def codes(raw):
    records = _decode(raw)["stockList"]
    if (
        not isinstance(records, list) or not 0 < len(records) <= 10_000
        or any(not isinstance(r, dict) or not isinstance(r.get("code"), str) for r in records)
    ):
        raise SourceError("invalid_security_index")
    return tuple(records)


def issuer(records, symbol):
    if not re.fullmatch(r"(?:6[0-9]{5}\.SH|0[0-9]{5}\.SZ)", symbol):
        raise SourceError("invalid_symbol")
    matches = [
        r.get("orgId") for r in records
        if r["code"] == symbol[:6] and r.get("category") == "A股"
    ]
    if not matches:
        return None
    if len(matches) != 1 or not isinstance(matches[0], str) or not _ID.fullmatch(matches[0]):
        raise SourceError("ambiguous_issuer")
    return matches[0]


def form(symbol, org, page, *, page_size=PAGE):
    if (
        not re.fullmatch(r"(?:6[0-9]{5}\.SH|0[0-9]{5}\.SZ)", symbol)
        or not isinstance(org, str) or not _ID.fullmatch(org)
        or type(page) is not int or not 1 <= page <= 4
        or type(page_size) is not int or page_size not in (CURRENT_PAGE, PAGE)
    ):
        raise SourceError("invalid_request")
    return dict(
        pageNum=str(page), pageSize=str(page_size),
        column="sse" if symbol.endswith(".SH") else "szse",
        tabName="fulltext", plate="", stock=symbol[:6]+","+org, searchkey="", secid="",
        category="category_ndbg_szsh", trade="", seDate=f"{FIRST}~{LAST}",
        sortName="", sortType="", isHLtitle="true",
    )


def _heading(title):
    text = "".join(normalize("NFKC", title).split())
    years = set(_YEAR.findall(text))
    year = int(next(iter(years))) if len(years) == 1 else None
    # Own corrections often start with 关于. Preserve indirect corrections
    # separately, without treating a subsidiary's report as the issuer's.
    if _REVISIONS.search(text):
        return year, "indirect_revision" if _INDIRECT.search(text) else "revision"
    if not year or "关于" in text or _INDIRECT.search(text) or len(_YEAR.findall(text)) != 1:
        return year, "other"
    if re.search(r"年?(?:年度报告|年报)(?:_?摘要|\(摘要\))$|年度业绩公告\(年度报告摘要\)$", text):
        return year, "summary"
    if re.search(r"(?:年度报告|年报)(?:\(全文\)|全文)?$", text):
        return year, "full"
    return year, "other"


def _notice(row, symbol, org):
    if not isinstance(row, dict):
        raise SourceError("bad_filing")
    article = str(row["announcementId"])
    when, title = row["announcementTime"], row["announcementTitle"]
    if (
        not _FILING.fullmatch(article) or type(when) is not int or not 0 < when < 3*10**12
        or not isinstance(title, str) or not 0 < len(title.strip()) <= 2048 or "\0" in title
    ):
        raise SourceError("missing_identity")
    day = datetime.fromtimestamp(when//1000, UTC).astimezone(SH).date()
    if not FIRST <= day <= LAST:
        raise SourceError("foreign_date")
    year, kind = _heading(title)
    path = row.get("adjunctUrl")
    if row.get("adjunctType") != "PDF" or path != f"finalpage/{day}/{article}.PDF":
        path = None
    if row.get("secCode") != symbol[:6] or row.get("orgId") != org:
        kind, path = "different_security", None
    return Notice(symbol, org, article, day, title, year, kind, path)


def parse(raw, symbol, org, page, *, page_size=PAGE):
    form(symbol, org, page, page_size=page_size)
    doc = _decode(raw)
    n, other, rows = doc["totalAnnouncement"], doc["totalRecordNum"], doc["announcements"]
    if rows is None and n == 0:
        rows = []
    if (
        type(n) is not int or type(other) is not int or n != other or not 0 <= n <= 4*page_size
        or not isinstance(rows, list) or page > max(1, (n+page_size-1)//page_size)
        or len(rows) != min(page_size, n-(page-1)*page_size)
        or doc.get("hasMore") is not (page*page_size < n)
    ):
        raise SourceError("invalid_page")
    return n, tuple(_notice(row, symbol, org) for row in rows)


def prefix(pages, symbol, org, *, page_size=PAGE):
    """Validate all available pages before resuming. A prefix can still be incomplete."""
    blocks, articles, expected = [], set(), None
    for pos, raw in enumerate(pages, 1):
        if expected is not None and (pos-1)*page_size >= expected:
            raise SourceError("unexpected_extra_pages")
        n, rows = parse(raw, symbol, org, pos, page_size=page_size)
        if expected is not None and n != expected:
            raise SourceError("changed_page_count")
        expected = n
        for row in rows:
            if row.article in articles:
                raise SourceError("missing_or_repeated_article")
            articles.add(row.article)
        blocks.append(rows)
    if expected is None:
        raise SourceError("missing_or_repeated_article")
    return expected, tuple(blocks)


def complete(pages, symbol, org, *, page_size=PAGE):
    expected, blocks = prefix(pages, symbol, org, page_size=page_size)
    result = tuple(row for block in blocks for row in block)
    if len(result) != expected:
        raise SourceError("missing_or_repeated_article")
    return result


def fetch(client, params=None):
    method, url = ("GET", STOCKS) if params is None else ("POST", ARCHIVE)
    try:
        with client.stream(
            method, url, data=params, headers=HEADERS,
            follow_redirects=False, timeout=18,
        ) as response:
            if response.status_code == 429:
                raise SourceError("rate_limited")
            if response.status_code != 200:
                raise SourceError(f"http_{response.status_code}")
            if str(response.url) != url:
                raise SourceError("unexpected_url")
            if response.headers.get("content-type", "").split(";")[0].lower() != "application/json":
                raise SourceError("not_json")
            body = bytearray()
            for chunk in response.iter_bytes(65536):
                if len(body)+len(chunk) > LIMIT:
                    raise SourceError("bad_length")
                body.extend(chunk)
            return bytes(body).decode("utf-8-sig")
    except httpx.HTTPError:
        raise SourceError("transport_error") from None
