"""Find issuer PDFs by annual publication date. A mirror is never a second issuer."""

import json
import re
from dataclasses import dataclass
from datetime import date, datetime
from unicodedata import normalize

from app.data_sources import annual_legacy, annual_notices, eastmoney, eastmoney_annual
from app.market.stock_board import StockBoard, stock_board

HOST = "https://np-anotice-stock.eastmoney.com"
PATH = "/api/security/ann"
SUMMARY = "001001001001002"
ID = re.compile(r"AN[0-9]{16,20}")
PAGE = 100
# One dual-catalogue exception. Both titles omit "摘要", and the mirror
# misclassifies the article. The exchange identifies a summary. Page 1 and
# the fiscal tables on pages 5–6 agree with the separately reviewed CNINFO
# summary. Pin the exact bytes, filing, unit and identity, never the prices.
REVIEWED = {
    "AN202204271561952796": dict(
        symbol="601225.SH", fiscal_year=2021, announced="2022-04-28",
        exchange_id="/disclosure/listedinfo/announcement/c/new/2022-04-28/"
                    "601225_20220428_7_moAjIclN.pdf",
        title="陕西煤业股份有限公司2021年年度报告", legal_name="陕西煤业股份有限公司",
        counterpart="https://static.cninfo.com.cn/finalpage/2022-04-28/1213161682.PDF",
        pdf_sha256="a15100380ee1ae7930c612700d685aa18f9b02d794d92c4aa097cfaec8a029aa",
        unit="万元", pages=26,
    ),
}


@dataclass(frozen=True, slots=True)
class Filing:
    symbol: str
    year: int
    day: date
    article: str
    title: str
    status: str
    published_at: str

    @property
    def url(self):
        if not ID.fullmatch(self.article):
            raise ValueError("unknown article identity")
        return f"https://pdf.dfcfw.com/pdf/H2_{self.article}_1.pdf"


def params(year, symbols, page):
    if (
        type(year) is not int or not 2016 <= year <= 2025
        or type(page) is not int or not 1 <= page <= 10
        or type(symbols) is not tuple or not 1 <= len(symbols) <= 10
        or symbols != tuple(sorted(set(symbols)))
        or any(stock_board(s) not in (StockBoard.SH_MAIN, StockBoard.SZ_MAIN)
               or not re.fullmatch(r"[0-9]{6}\.(?:SH|SZ)", s)
               or eastmoney.normalize_symbol(s[:6]) != s for s in symbols)
    ):
        raise ValueError("invalid filing search scope")
    return dict(
        sr=-1, page_size=PAGE, page_index=page, ann_type="A", f_node=1, s_node=1,
        begin_time=f"{year+1}-01-01", end_time=f"{year+1}-12-31",
        stock_list=",".join(s[:6] for s in symbols),
    )


def fetch(year, symbols, page):
    return eastmoney.EastmoneyDataSource(retries=1)._get_json_with_raw(
        HOST, PATH, params(year, symbols, page), max_bytes=2_000_000,
    )[1]


def by_day(year, symbol, day):
    if type(day) is not date or day.year != year + 1:
        raise ValueError("wrong exchange year")
    query = params(year, (symbol,), 1)
    del query["f_node"], query["s_node"]
    return dict(query, begin_time=str(day), end_time=str(day))


def fetch_day(year, symbol, day):
    return eastmoney.EastmoneyDataSource(retries=1)._get_json_with_raw(
        HOST, PATH, by_day(year, symbol, day), max_bytes=2_000_000,
    )[1]


def _read(raw, year, symbols, page, *, notice=None):
    params(year, symbols, page)
    doc = json.loads(
        raw, object_pairs_hook=eastmoney_annual._unique,
        parse_constant=eastmoney_annual._invalid_constant,
    )
    data = doc["data"]
    if doc["success"] != 1 or doc.get("error") or not isinstance(data, dict):
        raise ValueError("invalid announcement response")
    total, items = data["total_hits"], data["list"]
    if (
        type(total) is not int or not 0 <= total <= PAGE * 10 or not isinstance(items, list)
        or data["page_index"] != page or data["page_size"] != PAGE
        or len(items) != min(PAGE, total - PAGE * (page - 1))
        or page > max(1, (total + PAGE - 1) // PAGE)
    ):
        raise ValueError("annual filing page mismatch")
    result = []
    subset = {s[:6] for s in symbols}
    for item in items:
        art, codes = item["art_code"], item["codes"]
        by_code = {i["stock_code"] for i in codes}
        day = datetime.strptime(item["notice_date"], "%Y-%m-%d %H:%M:%S").date()
        if (
            not ID.fullmatch(art) or not by_code & subset or day.year != year + 1
            or not isinstance(item["title"], str) or not item["title"].strip()
            or (notice is not None and day != notice.day)
        ):
            raise ValueError("foreign filing or identity")
        title = re.sub(r"\s+", "", normalize("NFKC", item["title"]))
        parts = annual_notices.annual_title(title, year)
        if notice is None and len(codes) == 1:
            legacy = annual_legacy.REPORTS.get((codes[0]["stock_code"]+".SH", year))
            if legacy and art == legacy.article:
                if (
                    title != legacy.mirror_title or str(day) != legacy.day
                    or {c["column_code"] for c in item["columns"]} != {SUMMARY}
                ):
                    raise ValueError("unmatched historical issuer copy")
                parts = (title, "")
        if parts is None and notice is not None:
            # A full report may share this title. Both catalogues must identify
            # a summary and the original must still pass the PDF content checks.
            plain = title.split(":", 1)[-1]
            columns = {c["column_code"] for c in item["columns"]}
            reviewed = REVIEWED.get(art)
            verified_copy = (
                reviewed is not None and columns == {"001001001001001"}
                and title == notice.symbol[:6] + ":" + reviewed["title"]
                and notice.document_id == reviewed["exchange_id"]
                and notice.symbol == reviewed["symbol"] and year == reviewed["fiscal_year"]
                and str(day) == reviewed["announced"]
            )
            if (
                annual_notices.category_title(plain, year)
                and plain == re.sub(r"\s+", "", normalize("NFKC", notice.title))
                and (columns == {SUMMARY} or verified_copy)
            ):
                parts = (title, "")
        entries = ()
        if parts is not None:
            stamp = item.get("eiTime") or ""
            status = "uncertain"
            if re.search("更正|修订|修改|更新|修正|补充|重述|撤回|废止|取消", title):
                status = "revision"
            elif (
                len(codes) == 1 and parts[1] in ("", day.strftime("(%Y/%m/%d)"))
                and not re.search("关于|披露|子公司|参股|公告|附属", parts[0])
                and (
                    any(c["column_code"] == SUMMARY for c in item["columns"])
                    if notice is None
                    else title.split(":", 1)[-1] == re.sub(
                        r"\s+", "", normalize("NFKC", notice.title),
                    )
                )
                and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9:]{8}(:[0-9]{3})?", stamp)
                and datetime.strptime(stamp[:19], "%Y-%m-%d %H:%M:%S").date() <= day
            ):
                status = "original_candidate"
            # Count the article once for pagination, but veto all affected issuers.
            entries = tuple(
                Filing(eastmoney.normalize_symbol(code), year, day, art, item["title"],
                       status, stamp)
                for code in sorted(by_code & subset)
            )
        result.append((art, day, entries))
    return total, tuple(result)


def parse_day(raw, notice):
    if notice.kind != "original_candidate" or not notice.symbol.endswith(".SH"):
        raise ValueError("unverified official announcement")
    total, rows = _read(raw, notice.year, (notice.symbol,), 1, notice=notice)
    if len(rows) != total or len(set(row[0] for row in rows)) != total:
        raise ValueError("missing or repeated same-day announcements")
    return total, tuple(r for _, _, group in rows for r in group)


def parse(raw, year, symbols, page):
    total, items = _read(raw, year, symbols, page)
    return max(1, (total + PAGE - 1) // PAGE), total, len(items)


def complete(raw_pages, year, symbols):
    hits, seen, prior, result = None, set(), None, []
    for page, raw in enumerate(raw_pages, 1):
        total, items = _read(raw, year, symbols, page)
        if hits is not None and total != hits:
            raise ValueError("filing count drift")
        hits = total
        for article, day, filings in items:
            if article in seen or prior is not None and day > prior:
                raise ValueError("unstable issuer announcement pages")
            seen.add(article)
            prior = day
            result.extend((page, filing) for filing in filings)
    if len(seen) != hits:
        raise ValueError("missing filing observations")
    return tuple(result)
