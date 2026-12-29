"""Public SH/SZ annual-summary search pages. A listing is not proof of first disclosure."""

import json
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime
from unicodedata import normalize

import httpx

from app.data_sources import annual_legacy as legacy

MAX_BYTES = 2_000_000
MAX_TOTAL = 10_000
_SH = "https://query.sse.com.cn/security/stock/queryCompanyBulletin.do"
_SZ = "https://www.szse.cn/api/disc/announcement/annList"
_SH_FILES = "https://static.sse.com.cn"
_SZ_FILES = "https://disc.static.szse.cn"
_PATH_DATE = r"([0-9]{4}-[0-9]{2}-[0-9]{2})"
_SH_PATH = re.compile(
    r"/disclosure/listedinfo/announcement//?c/(?:new/)?" + _PATH_DATE
    + r"/[a-zA-Z0-9_-]{1,160}\.(?i:pdf)"
)
_STAR_PATH = re.compile(
    r"/disclosure/listedinfo/bulletin/star/c/68[0-9]{4}_([0-9]{8})_[a-zA-Z0-9_-]{1,64}\.(?i:pdf)"
)
_SZ_PATH = re.compile(
    r"/disc/disk[0-9]{2}/finalpage/" + _PATH_DATE
    + r"/[a-zA-Z0-9_-]{1,160}\.(?i:pdf)"
)


class NoticeError(ValueError):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True, slots=True)
class Plan:
    venue: str
    year: int

    def __post_init__(self):
        if (
            self.venue not in ("SH", "SZ") or type(self.year) is not int
            or not 2016 <= self.year <= 2025
        ):
            raise NoticeError("invalid_plan")

    @property
    def url(self) -> str:
        return _SH if self.venue == "SH" else _SZ

    @property
    def size(self) -> int:
        return 100 if self.venue == "SH" else 50

    @property
    def keyword(self) -> str:
        return f"{self.year}年年度报告摘要"


@dataclass(frozen=True, slots=True)
class Notice:
    symbol: str
    year: int
    day: date
    title: str
    document_id: str
    url: str
    kind: str


@dataclass(frozen=True, slots=True)
class Page:
    plan: Plan
    page: int
    total: int
    pages: int
    notices: tuple[Notice, ...]
    row_count: int


def plans() -> tuple[Plan, ...]:
    return tuple(Plan(v, y) for y in range(2016, 2026) for v in ("SH", "SZ"))


def params(plan: Plan, page: int) -> dict:
    if type(plan) is not Plan or type(page) is not int or not 1 <= page <= MAX_TOTAL // plan.size:
        raise NoticeError("invalid_page")
    start, end = f"{plan.year + 1}-01-01", f"{plan.year + 1}-12-31"
    if plan.venue == "SH":
        return {
            "isPagination": "true", "productId": "",
            "securityType": "0101,120100,020100,020200,120200",
            "beginDate": start, "endDate": end, "keyWord": plan.keyword,
            "pageHelp.pageSize": plan.size, "pageHelp.pageNo": page,
            "pageHelp.beginPage": page, "pageHelp.endPage": page, "pageHelp.cacheSize": 1,
        }
    return {
        "seDate": [start, end], "pageSize": plan.size, "pageNum": page,
        "searchKey": [plan.keyword], "channelCode": ["listedNotice_disc"],
    }


def targeted(plan, symbol, *, category=False):
    if plan.venue != "SH" or not re.fullmatch(r"6[0-9]{5}\.SH", symbol):
        raise NoticeError("invalid_issuer")
    return dict(params(plan, 1), productId=symbol[:6], keyWord="年度报告" if category else "摘要")


def fetch(plan: Plan, page: int, *, symbol=None, category=False) -> str:
    """Return the exact UTF-8 response for raw capture. Parse before accepting a page."""
    if (symbol is not None and page != 1) or (category and not symbol):
        raise NoticeError("invalid_page")
    query = params(plan, page) if symbol is None else targeted(plan, symbol, category=category)
    if plan.venue == "SH":
        method, kwargs = "GET", {"params": query}
        referer = "https://www.sse.com.cn/"
    else:
        method, kwargs = "POST", {"json": query}
        referer = "https://www.szse.cn/disclosure/listed/notice/index.html"
    try:
        with httpx.stream(
            method, plan.url, **kwargs, headers={"Referer": referer, "Accept-Encoding": "identity"},
            timeout=25, follow_redirects=False,
        ) as response:
            if response.status_code == 429:
                raise NoticeError("rate_limited")
            if response.status_code != 200 or str(response.url).split("?", 1)[0] != plan.url:
                raise NoticeError("http_error")
            if response.headers.get("content-encoding", "identity") != "identity":
                raise NoticeError("unexpected_encoding")
            length = response.headers.get("content-length")
            if length is not None and (
                not re.fullmatch(r"[0-9]{1,10}", length) or int(length) > MAX_BYTES
            ):
                raise NoticeError("oversize")
            body = bytearray()
            for block in response.iter_raw(chunk_size=65_536):
                if len(body) + len(block) > MAX_BYTES:
                    raise NoticeError("oversize")
                body.extend(block)
            if not body or (length is not None and int(length) != len(body)):
                raise NoticeError("bad_body")
            return body.decode("utf-8")
    except httpx.HTTPError:
        raise NoticeError("transport_error") from None
    except UnicodeError:
        raise NoticeError("invalid_utf8") from None


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise NoticeError("duplicate_key")
    return result


def _invalid_number(_):
    raise NoticeError("invalid_number")


def _json(raw):
    if type(raw) is not str or not raw or len(raw) > MAX_BYTES:
        raise NoticeError("bad_body")
    try:
        if len(raw.encode("utf-8")) > MAX_BYTES:
            raise NoticeError("oversize")
        data = json.loads(raw, object_pairs_hook=_object, parse_constant=_invalid_number)
    except NoticeError:
        raise
    except (ValueError, RecursionError):
        raise NoticeError("invalid_json") from None
    if type(data) is not dict:
        raise NoticeError("invalid_envelope")
    return data


def _count(plan, page, total):
    if type(total) is not int or not 1 <= total <= MAX_TOTAL:
        raise NoticeError("invalid_total")
    pages = (total + plan.size - 1) // plan.size
    if not 1 <= page <= pages:
        raise NoticeError("out_of_range")
    return pages, min(plan.size, total - (page - 1) * plan.size)


def _envelope(data, plan, page, query):
    if plan.venue == "SH":
        help_ = data.get("pageHelp")
        if type(help_) is not dict or any(
            data.get(k) != query[k] for k in (
                "beginDate", "endDate", "keyWord", "isPagination", "productId", "securityType",
            )
        ):
            raise NoticeError("wrong_query")
        total, rows = help_.get("total"), data.get("result")
        if query["productId"] and type(total) is int and total == 0 and page == 1:
            pages, count = 0, 0
        else:
            pages, count = _count(plan, page, total)
        expected = dict(
            pageNo=page, pageSize=plan.size, beginPage=page, endPage=page, cacheSize=1,
            pageCount=pages,
        )
        if any(type(help_.get(k)) is not int or help_[k] != v for k, v in expected.items()):
            raise NoticeError("wrong_pagination")
        if help_.get("data") != rows:
            raise NoticeError("disagreeing_rows")
    else:
        # SZSE does not echo the page number. Its full sequence is checked in complete().
        total, rows = data.get("announceCount"), data.get("data")
        pages, count = _count(plan, page, total)
    if type(rows) is not list or len(rows) != count or any(type(r) is not dict for r in rows):
        raise NoticeError("wrong_row_count")
    return total, pages, tuple(rows)


def annual_title(text, year):
    """Recognize only explicit annual summaries for this fiscal year."""
    cn = str(year).translate(str.maketrans("0123456789", "零一二三四五六七八九"))
    pattern = (
        rf"(?<![0-9])(?:{year}(?:年?年度报告(?:_?摘要|\(摘要\))|年年报摘要)"
        rf"|(?:{cn}|{year})年度业绩公告\(年度报告摘要\))"
    )
    result = re.split(pattern, text)
    return tuple(result) if len(result) == 2 else None


def _kind(plan, row, title, code):
    text = re.sub(r"\s+", "", normalize("NFKC", title))
    if re.search("已取消|撤回|撤销|作废|废止|取消披露", text):
        return "cancelled"
    parts = annual_title(text, plan.year)
    if parts is None:
        return "uncertain"
    if re.search("修订|更正|修正|修改|更新|调整|补充|更改|变更", text):
        return "revision"
    prefix, suffix = parts
    if suffix or re.search("关于|公告|披露|子公司|参股|附属|[0-9]{4}年", prefix):
        return "uncertain"
    if plan.venue == "SH":
        if not code.startswith(("6", "9")):
            return "uncertain"
        if not row["URL"].rsplit("/", 1)[1].startswith(code + "_"):
            return "uncertain"
        category = row.get("BULLETIN_HEADING"), row.get("BULLETIN_TYPE")
        if category != ("定期报告", "年报摘要"):
            if category == ("临时公告", "其它") and _company(prefix):
                return "named_candidate"
            return "uncertain"
    else:
        if not code.startswith(("0", "2", "3")):
            return "uncertain"
        names = row.get("secName")
        if not isinstance(names, list) or len(names) != len(row["secCode"]):
            return "uncertain"
        name = names[row["secCode"].index(code)]
        if not isinstance(name, str) or not name.strip():
            return "uncertain"
        label = re.sub(r"\s+", "", normalize("NFKC", name))
        if prefix != label + ":":
            if prefix.startswith(label + ":") and _company(prefix[len(label) + 1:]):
                return "named_candidate"
            prior = legacy.RENAMED.get(str(row.get("annId")))
            if (
                prior and prior.code == code and prior.year == plan.year
                and row["secCode"] == [code] and text == prior.title
            ):
                return "historical_name"
            return "uncertain"
    return "original_candidate"


def _company(name):
    # A full legal name requires independent title and PDF checks at the consumer.
    return re.fullmatch(r"[\u4e00-\u9fff()]{2,40}股份有限公司", name)


def category_title(text, year):
    """No explicit 摘要 in the title. Requires a verified summary classification."""
    return (
        re.fullmatch(rf"[\u4e00-\u9fff()]{{2,50}}{year}年?年度报告", text) is not None
        and not re.search("关于|子公司|参股|更正|修订|更新|修改|补充|调整|撤回|取消", text)
    )


def _notices(plan, row):
    sh = plan.venue == "SH"
    title = row.get("TITLE" if sh else "title")
    path = row.get("URL" if sh else "attachPath")
    when = row.get("SSEDATE" if sh else "publishTime")
    if type(title) is not str or not title.strip() or len(title) > 2048 or "\x00" in title:
        raise NoticeError("invalid_title")
    try:
        title.encode("utf-8")
    except UnicodeError:
        raise NoticeError("invalid_title") from None
    match = (_SH_PATH if sh else _SZ_PATH).fullmatch(path) if type(path) is str else None
    fiscal_path = False
    if (
        not match and sh and isinstance(path, str)
        and str(row.get("SECURITY_CODE")).startswith("68")
    ):
        match = _STAR_PATH.fullmatch(path)
        # Some early STAR summaries use the fiscal year, not a publication timestamp.
        code = str(row.get("SECURITY_CODE"))
        fiscal_path = (
            re.fullmatch(r"68[0-9]{4}", code) is not None
            and path == f"/disclosure/listedinfo/bulletin/star/c/{code}_{plan.year}_nzy.pdf"
        )
    if not match and not fiscal_path:
        raise NoticeError("invalid_attachment")
    try:
        if match:
            date.fromisoformat(match[1])
        fmt = "%Y-%m-%d" if sh else "%Y-%m-%d %H:%M:%S"
        stamp = datetime.strptime(when, fmt)
    except (TypeError, ValueError):
        raise NoticeError("invalid_date") from None
    if when != stamp.strftime(fmt) or stamp.year != plan.year + 1:
        raise NoticeError("wrong_year")
    if sh:
        # Older SH filings may reuse filenames on different dates.
        codes = [row.get("SECURITY_CODE")]
        document_id, url = path, _SH_FILES + path
    else:
        codes = row.get("secCode")
        if type(row.get("annId")) is not int or not 1 <= row["annId"] < 10**18:
            raise NoticeError("invalid_document_id")
        document_id, url = str(row["annId"]), _SZ_FILES + path
    if (
        type(codes) is not list or not 1 <= len(codes) <= 20
        or any(type(c) is not str or not re.fullmatch(r"[0-9]{6}", c) for c in codes)
        or len(set(codes)) != len(codes)
    ):
        raise NoticeError("invalid_symbol")
    return tuple(
        Notice(f"{c}.{plan.venue}", plan.year, stamp.date(), title, document_id, url,
               _kind(plan, row, title, c))
        for c in codes
    )


def _validated(raw, plan, page):
    query = params(plan, page)
    total, pages, rows = _envelope(_json(raw), plan, page, query)
    notices = tuple(n for row in rows for n in _notices(plan, row))
    if not any(plan.keyword in re.sub(r"\s+", "", normalize("NFKC", n.title)) for n in notices):
        raise NoticeError("unmatched_page")
    if len({(n.symbol, n.document_id) for n in notices}) != len(notices):
        raise NoticeError("duplicate_document")
    return Page(plan, page, total, pages, notices, len(rows)), rows


def parse(raw: str, plan: Plan, page: int) -> Page:
    return _validated(raw, plan, page)[0]


def issuer_page(raw, plan, symbol, *, category=False):
    query = targeted(plan, symbol, category=category)
    total, size, rows = _envelope(_json(raw), plan, 1, query)
    if size > 1 or total != len(rows):
        raise NoticeError("incomplete_issuer_search")
    reports, seen = [], set()
    for row in rows:
        if row.get("SECURITY_CODE") != symbol[:6] or not isinstance(row.get("TITLE"), str):
            raise NoticeError("foreign_issuer")
        text = re.sub(r"\s+", "", normalize("NFKC", row["TITLE"]))
        if category:
            if row.get("BULLETIN_TYPE") != "年报摘要":
                continue
        elif annual_title(text, plan.year) is None:
            continue
        item, = _notices(plan, row)
        if category and annual_title(text, plan.year) is None:
            # Some SH summaries and full reports share their title but have
            # distinct types and document IDs. Keep doubtful rows as vetoes.
            if (
                row.get("BULLETIN_HEADING") == "定期报告"
                and row["URL"].rsplit("/", 1)[1].startswith(symbol[:6] + "_")
                and category_title(text, plan.year)
            ):
                item = replace(item, kind="original_candidate")
        if item.document_id in seen:
            raise NoticeError("duplicate_document")
        seen.add(item.document_id)
        reports.append(item)
    return total, tuple(reports)


def historical_summary(raw, plan, symbol, *, category):
    """Read previously archived searches, after verifying the original search plan."""
    reviewed = legacy.REPORTS[symbol, plan.year]
    query = targeted(plan, symbol, category=category)
    total, size, rows = _envelope(_json(raw), plan, 1, query)
    if size > 1 or total != len(rows) or any(r.get("SECURITY_CODE") != symbol[:6] for r in rows):
        raise NoticeError("incomplete_issuer_search")
    matches = [
        r for r in rows if r.get("BULLETIN_HEADING") == "定期报告"
        and r.get("BULLETIN_TYPE") == "年报摘要"
    ]
    if not matches:
        return None
    if len(matches) != 1:
        raise NoticeError("ambiguous_summary")
    item, = _notices(plan, matches[0])
    if (
        item.document_id != reviewed.path or str(item.day) != reviewed.day
        or legacy.compact(item.title) != reviewed.title
    ):
        raise NoticeError("unmatched_historical_summary")
    return replace(item, kind="historical_summary")


def validated_rows(raw: str, plan: Plan, page: int) -> tuple[dict, ...]:
    """Return the exact source records before expansion to individual security codes."""
    return _validated(raw, plan, page)[1]


def complete(plan: Plan, pages: Iterable[Page] | Mapping[int, Page]) -> tuple[Notice, ...]:
    """Check every requested page and reject overlaps that could conceal missing records."""
    params(plan, 1)
    if isinstance(pages, Mapping):
        if any(type(v) is not Page or type(k) is not int or v.page != k for k, v in pages.items()):
            raise NoticeError("wrong_page_key")
        pages = pages.values()
    ordered = list(pages)
    if not ordered or any(type(p) is not Page or p.plan != plan for p in ordered):
        raise NoticeError("wrong_plan")
    ordered.sort(key=lambda p: p.page)
    total = ordered[0].total
    expected, _ = _count(plan, 1, total)
    if len(ordered) != expected:
        raise NoticeError("missing_page")
    result, seen = [], set()
    for number, p in enumerate(ordered, 1):
        _, count = _count(plan, number, total)
        if (
            p.total != total or p.page != number or p.pages != expected or p.row_count != count
            or not count <= len(p.notices) <= 20 * count
        ):
            raise NoticeError("inconsistent_page")
        for n in p.notices:
            key = (n.symbol, n.document_id)
            if key in seen:
                raise NoticeError("duplicate_document")
            if n.year != plan.year or n.day.year != plan.year + 1 or not n.symbol.endswith(
                "." + plan.venue
            ):
                raise NoticeError("inconsistent_notice")
            if result and result[-1].day < n.day:
                raise NoticeError("out_of_order")
            seen.add(key)
            result.append(n)
    candidates = Counter(n.symbol for n in result if n.kind == "original_candidate")
    return tuple(
        replace(n, kind="uncertain")
        if n.kind == "original_candidate" and candidates[n.symbol] != 1 else n
        for n in result
    )
