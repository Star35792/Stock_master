"""Reviewed FY2020 SSE delisting exceptions. Issuer diagnostics only, never a PIT feed."""

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from unicodedata import normalize

import httpx
from pypdf import PdfReader

from app.data_sources import annual_notices, annual_report_text

SYMBOL, YEAR = "600247.SH", 2020
ISSUER = "吉林成城集团股份有限公司"
DISCLOSED = "2021-07-01"
INDEX = "https://www.sse.com.cn/services/information/delisting/"
QUERY = "https://query.sse.com.cn/commonQuery.do"
SQL_ID = "COMMON_SSE_FW_XXFW_YTSGSXX_L"
PAGES, PAGE_SIZE, PAGE_BYTES = (2, 3), 25, 50_000
PREFIX = "/services/information/delisting/c/600247_20210701_"
DOCUMENTS = {3: "2020年年度报告", 4: "2020年度审计报告", 8: "2020年年度报告摘要"}
PDF = f"https://www.sse.com.cn{PREFIX}3.pdf"
# Only this reviewed edition is supported. A replacement needs a separate review.
PDF_SHA256 = "48ef30f2bb8210d3e07308d614c249ea50ebac838321fc5503255d68e170a173"
PDF_BYTES = 2_832_992
AUDIT_ID = "尤振审字[2021]第0576号"
AUDIT_DATE = "2021-06-29"
OPINION = "无法表示意见"
SECTIONS = {"balance": (56, 59), "income": (62, 64), "cash_flow": (66, 69)}


class ArchiveError(ValueError):
    """Fixed reason codes safe for capture receipts."""


@dataclass(frozen=True)
class SummaryEdition:
    symbol: str
    issuer: str
    disclosed: str
    directory_pages: tuple[int, ...]
    attachment: int
    titles: dict[int, str]
    size: int
    sha256: str
    page_count: int
    table_pages: tuple[int, ...]
    auditor: str
    opinion: str

    def path(self, suffix):
        stamp = self.disclosed.replace("-", "")
        return f"/services/information/delisting/c/{self.symbol[:6]}_{stamp}_{suffix}.pdf"

    @property
    def url(self):
        return "https://www.sse.com.cn" + self.path(self.attachment)


# The legacy directory may use one title for many attachments, or call the summary
# 正文. Bind every reviewed summary to its own directory evidence and PDF digest.
SUPPLEMENTS = {s.symbol: s for s in (
    SummaryEdition(
        "600086.SH", "东方金钰股份有限公司", "2021-04-30", (3, 4), 14,
        {14: "东方金钰2020年年度报告摘要", 18: "东方金钰股份有限公司2020年年度报告"},
        303_117, "208b37e3f1c8e9b519a364b008b852a9ffa7abe3cf3275a35634b6c9c44ab88d",
        11, (4, 5), "大华", "无法表示意见",
    ),
    SummaryEdition(
        "600677.SH", "航天通信控股集团股份有限公司", "2021-04-17", (6, 7), 1,
        dict.fromkeys(range(1, 19), "航天通信2020年年报等"),
        271_862, "442108a3f5bdbc47b733b7e95bf4d1c1956f28288f569250259483c471b50e5e",
        10, (5,), "立信", "保留意见",
    ),
    SummaryEdition(
        "600978.SH", "宜华生活科技股份有限公司", "2021-04-30", (5,), 4,
        {
            1: "宜华生活科技股份有限公司2020年年度报告",
            4: "宜华生活科技股份有限公司2020年年度报告正文",
        },
        397_924, "60a267ece58eeb3138354029db96f32c8446ed13bcb4d24b135a3468625ff98e",
        7, (3, 4), "鹏盛", "无法表示意见",
    ),
)}
SUPPLEMENT_PAGES = tuple(sorted({p for s in SUPPLEMENTS.values() for p in s.directory_pages}))


def _edition(symbol):
    if not isinstance(symbol, str) or symbol not in SUPPLEMENTS:
        raise ArchiveError("unreviewed_issuer")
    return SUPPLEMENTS[symbol]


def params(page: int) -> dict:
    if type(page) is not int or page not in PAGES + SUPPLEMENT_PAGES:
        raise ArchiveError("invalid_archive_page")
    return {
        "isPagination": "true", "sqlId": SQL_ID, "ISZB": "0", "pageHelp.pageSize": PAGE_SIZE,
        "pageHelp.cacheSize": 1, "pageHelp.pageNo": page, "pageHelp.beginPage": page,
        "pageHelp.endPage": page,
    }


def _get(page: int | None, *, summary: SummaryEdition | None = None) -> bytes:
    query = params(page) if page is not None else None
    url = httpx.URL(QUERY, params=query) if query else httpx.URL(summary.url if summary else PDF)
    limit = PAGE_BYTES if query else (summary.size if summary else annual_report_text.MAX_BYTES)
    mime = "application/json" if query else "application/pdf"
    headers = {"Referer": INDEX, "Accept-Encoding": "identity", "Accept": mime}
    try:
        with httpx.stream(
            "GET", url, headers=headers, timeout=25, follow_redirects=False,
        ) as response:
            if response.status_code == 429:
                raise ArchiveError("rate_limited")
            if response.status_code != 200 or response.url != url:
                raise ArchiveError("http_error")
            if (
                response.headers.get("content-encoding", "identity") != "identity"
                or response.headers.get("content-type", "").split(";")[0].strip().lower() != mime
            ):
                raise ArchiveError("unexpected_encoding_or_type")
            length = response.headers.get("content-length")
            if length is not None and (
                not re.fullmatch("[0-9]{1,10}", length) or int(length) > limit
            ):
                raise ArchiveError("oversize")
            body = bytearray()
            for chunk in response.iter_raw(chunk_size=65_536):
                if len(body) + len(chunk) > limit:
                    raise ArchiveError("oversize")
                body.extend(chunk)
            if not body or (length is not None and len(body) != int(length)):
                raise ArchiveError("truncated")
            return bytes(body)
    except httpx.HTTPError:
        raise ArchiveError("transport_error") from None


def fetch_page(page: int) -> str:
    params(page)
    try:
        return _get(page).decode("utf-8")
    except UnicodeError:
        raise ArchiveError("invalid_utf8") from None


def fetch_pdf() -> bytes:
    return _get(None)


def fetch_summary(symbol: str) -> bytes:
    return _get(None, summary=_edition(symbol))


def parse_page(raw: str, page: int) -> tuple[int, list[dict]]:
    params(page)
    try:
        obj = annual_notices._json(raw)
    except annual_notices.NoticeError:
        raise ArchiveError("invalid_archive_json") from None
    meta, rows = obj.get("pageHelp"), obj.get("result")
    if (
        len(raw.encode()) > PAGE_BYTES or obj.get("sqlId") != SQL_ID
        or obj.get("isPagination") != "true" or obj.get("actionErrors") != []
        or obj.get("fieldErrors") != {} or not isinstance(meta, dict)
        or not isinstance(rows, list) or len(rows) != PAGE_SIZE or meta.get("data") != rows
    ):
        raise ArchiveError("wrong_archive_envelope")
    total = meta.get("total")
    if type(total) is not int or total < max(PAGES[-1], page) * PAGE_SIZE:
        raise ArchiveError("wrong_archive_total")
    expected = dict(
        pageNo=page, beginPage=page, endPage=page, pageSize=PAGE_SIZE, cacheSize=1,
        pageCount=(total + PAGE_SIZE - 1) // PAGE_SIZE,
    )
    if any(type(meta.get(k)) is not int or meta[k] != v for k, v in expected.items()):
        raise ArchiveError("wrong_archive_pagination")
    for n, row in enumerate(rows, start=(page - 1) * PAGE_SIZE + 1):
        if (
            not isinstance(row, dict) or row.get("NUM") != str(n)
            or not all(isinstance(row.get(k), str) and row[k] for k in (
                "DISCLOSE_DATE", "SECURITY_CODE", "TITLE", "URL",
            ))
        ):
            raise ArchiveError("invalid_archive_row")
        try:
            if date.fromisoformat(row["DISCLOSE_DATE"]).isoformat() != row["DISCLOSE_DATE"]:
                raise ValueError
        except ValueError:
            raise ArchiveError("invalid_archive_date") from None
    return total, rows


def _window(pages, expected):
    if set(pages) != set(expected):
        raise ArchiveError("incomplete_archive")
    parts = [parse_page(pages[p], p) for p in expected]
    rows = [r for _, items in parts for r in items]
    dates = [row["DISCLOSE_DATE"] for row in rows]
    if (
        len({n for n, _ in parts}) != 1 or dates != sorted(dates, reverse=True)
        or len({r["URL"] for r in rows}) != len(rows)
    ):
        raise ArchiveError("inconsistent_archive")
    return parts[0][0], rows


def directory(pages: dict[int, str]) -> dict:
    """Bind title, legacy URL and date, including the two adjacent non-target documents."""
    n, rows = _window(pages, PAGES)
    selected = {}
    for suffix, title in DOCUMENTS.items():
        path = f"{PREFIX}{suffix}.pdf"
        matches = [r for r in rows if r["TITLE"] == ISSUER + title or r["URL"] == path]
        if (
            len(matches) != 1 or matches[0]["URL"] != path or matches[0]["TITLE"] != ISSUER + title
            or matches[0]["DISCLOSE_DATE"] != DISCLOSED
            or matches[0]["SECURITY_CODE"] not in ("-", SYMBOL[:6])
        ):
            raise ArchiveError("wrong_archive_document")
        selected[suffix] = int(matches[0]["NUM"])
    return {"directory_total": n, "document_rows": selected}


def summary_directory(symbol: str, pages: dict[int, str]) -> dict:
    edition = _edition(symbol)
    n, rows = _window(pages, edition.directory_pages)
    paths = {edition.path(i): i for i in edition.titles}
    selected = {}
    for row in rows:
        suffix = paths.get(row["URL"])
        if suffix is None and row["TITLE"] not in edition.titles.values():
            continue
        if (
            suffix is None or row["TITLE"] != edition.titles[suffix]
            or row["DISCLOSE_DATE"] != edition.disclosed
            or row["SECURITY_CODE"] not in ("-", symbol[:6])
        ):
            raise ArchiveError("wrong_archive_document")
        selected[suffix] = int(row["NUM"])
    if selected.keys() != edition.titles.keys():
        raise ArchiveError("missing_archive_document")
    return dict(
        directory_total=n, document_rows=selected, title=edition.titles[edition.attachment],
        summary_row=selected[edition.attachment], url=edition.url, disclosed=edition.disclosed,
    )


def _require(ok, reason="wrong_filing_identity"):
    if not ok:
        raise ArchiveError(reason)


def _compact(text):
    return "".join(text.split())


def _section(pages, kind, name):
    first, last = SECTIONS[kind]
    text = "\n".join(pages[p] for p in range(first, last + 1))
    start, end = "合并" + name, "母公司" + name
    _require(text.count(start) == text.count(end) == 1, "wrong_statement_boundary")
    _, _, block = text.partition(start)
    block, stop, _ = block.partition(end)
    header = _compact(block)
    period = "2020年1—12月单位:元币种:人民币项目附注2020年度2019年度"
    if kind == "balance":
        period = (
            f"2020年12月31日编制单位:{ISSUER}单位:元币种:人民币"
            "项目附注2020年12月31日2019年12月31日"
        )
    _require(stop and header.startswith(period), "wrong_statement_period_or_unit")
    return block


_AMOUNT = r"-?\s*\d{1,3}(?:,\d{3})*\.\d{2}"


def _current(block, label, *, columns=2):
    # Wrapped labels are common. Missing cells must never shift the prior year to the left.
    key = r"\s*".join(map(re.escape, label))
    tail = rf"\s+{_AMOUNT}" * (columns - 1)
    pattern = rf"^{key}\s+({_AMOUNT}){tail}$"
    values = re.findall(pattern, block, re.MULTILINE)
    _require(len(values) == 1, "ambiguous_or_missing_amount")
    return Decimal(_compact(values[0]).replace(",", ""))


def _statements(pages):
    balance = _section(pages, "balance", "资产负债表")
    income = _section(pages, "income", "利润表")
    cash = _section(pages, "cash_flow", "现金流量表")
    profit = '(净亏损以“-”号填列)'
    values = dict(
        assets_total=_current(balance, "资产总计"),
        total_debt=_current(balance, "负债合计"),
        holder_equity_total=_current(balance, "所有者权益(或股东权益)合计"),
        parent_equity=_current(balance, "归属于母公司所有者权益(或股东权益)合计"),
        revenue=_current(income, "其中:营业收入七、(61)"),
        profit_total=_current(income, '四、利润总额(亏损总额以“-”号填列)'),
        # Only FY2020 is present here. Verify against total profit minus net profit.
        income_tax_expense=_current(income, "减:所得税费用七、(76)", columns=1),
        net_profit=_current(income, "五、净利润" + profit),
        parent_holder_net_profit=_current(income, "1.归属于母公司股东的净利润" + profit),
        basic_eps=_current(income, "(一)基本每股收益(元/股)"),
        act_cash_flow_net=_current(cash, "经营活动产生的现金流量净额"),
        invest_cash_flow_net=_current(cash, "投资活动产生的现金流量净额"),
        cash_equivalents_net_addition=_current(cash, "五、现金及现金等价物净增加额"),
        financing_cash_flow_net=None,
        exchange_effect=None,
    )
    v = values
    _require(
        "筹资活动产生的现金流量净额四、汇率变动对现金及现金等价物的影响五、" in _compact(cash),
        "unexpected_cash_cells",
    )
    closing = _current(cash, "六、期末现金及现金等价物余额")
    _require(
        v["assets_total"] == v["total_debt"] + v["holder_equity_total"]
        == _current(balance, "负债和所有者权益(或股东权益)总计")
        and v["holder_equity_total"] == v["parent_equity"] + _current(balance, "少数股东权益")
        and v["profit_total"] - v["income_tax_expense"] == v["net_profit"]
        == v["parent_holder_net_profit"] + _current(income, "2.少数股东损益" + profit)
        and v["act_cash_flow_net"] == (
            _current(cash, "经营活动现金流入小计") - _current(cash, "经营活动现金流出小计")
        )
        and closing == _current(balance, "货币资金七、(1)")
        == _current(cash, "加:期初现金及现金等价物余额") + v["cash_equivalents_net_addition"],
        "statement_identity_failed",
    )
    return values


def _verify(pages):
    pages = {
        p: "\n".join(line.strip() for line in normalize("NFKC", text).splitlines() if line.strip())
        for p, text in pages.items()
    }
    _require(
        _compact(pages[1]) ==
        f"2020年年度报告1/185公司代码:600247公司简称:退市成城{ISSUER}2020年年度报告"
    )
    _require(
        "尤尼泰振青会计师事务所(特殊普通合伙)为本公司出具了无法表示意见的审计报告"
        in _compact(pages[2])
        and f"{AUDIT_ID}{ISSUER}全体股东:一、{OPINION}" in _compact(pages[52])
        and "中国·青岛二〇二一年六月二十九日二、财务报表" in _compact(pages[56]),
        "wrong_audit_opinion_or_date",
    )
    values = _statements(pages)
    _require(
        "主要会计数据单位:元币种:人民币主要会计数据2020年2019年" in _compact(pages[6])
        and "2020年末2019年末" in _compact(pages[7]), "wrong_summary_header",
    )
    for p, key, label in (
        (6, "revenue", "营业收入"), (6, "parent_holder_net_profit", "归属于上市公司股东的净利润"),
        (6, "act_cash_flow_net", "经营活动产生的现金流量净额"),
        (7, "assets_total", "总资产"), (7, "parent_equity", "归属于上市公司股东的净资产"),
        (7, "basic_eps", "基本每股收益(元/股)"),
    ):
        _require(values[key] == _current(pages[p], label, columns=4), "summary_mismatch")
    return values


def parse_pdf(body: bytes) -> dict[str, Decimal | None]:
    _require(
        type(body) is bytes and len(body) <= annual_report_text.MAX_BYTES
        and body.startswith(b"%PDF-") and b"%%EOF" in body[-1024:]
        and sha256(body).hexdigest() == PDF_SHA256,
        "unreviewed_filing",
    )
    try:
        reader = PdfReader(BytesIO(body))
        _require(not reader.is_encrypted and len(reader.pages) == 185, "wrong_filing_extent")
        wanted = [1, 2, 6, 7, 52, *(n for a, b in SECTIONS.values() for n in range(a, b + 1))]
        pages = {n: reader.pages[n - 1].extract_text() for n in wanted}
    except ArchiveError:
        raise
    except Exception:
        raise ArchiveError("unreadable_filing") from None
    return _verify(pages)


_FLOW_LABELS = {
    "revenue": "营业收入",
    "parent_holder_net_profit": "归属于上市公司股东的净利润",
    "adjusted_parent_profit": "归属于上市公司股东的扣除非经常性损益的净利润",
    "act_cash_flow_net": "经营活动产生的现金流量净额",
}
_SUMMARY_LABELS = {
    "assets_total": "总资产", **_FLOW_LABELS,
    "parent_equity": "归属于上市公司股东的净资产", "basic_eps": "基本每股收益(元/股)",
}
_ANNUAL_HEAD = "近3年的主要会计数据和财务指标单位:元币种:人民币2020年2019年本年比上年增减(%)2018年"
_QUARTER_HEAD = (
    "报告期分季度的主要会计数据单位:元币种:人民币"
    "第一季度(1-3月份)第二季度(4-6月份)第三季度(7-9月份)第四季度(10-12月份)"
)
# Only comparative cells in the 600677 edition have spaces inside digit groups.
_PEER = r"-?[0-9]{1,3}(?:, *[0-9] *[0-9] *[0-9])*\. *[0-9]{2,4}"
_NUMBER = r"-? *[0-9]{1,3}(?:,[0-9]{3})*\."


def _summary_amounts(block, label, *, places=2, peers=0):
    key = r"\s*".join(map(re.escape, label))
    value = rf"({_NUMBER}[0-9]{{{places}}})"
    # Match the complete row. No fall-through from a blank current cell to a prior year.
    cells = value + (rf" +{_PEER}" * peers if peers else f" +{value}" * 3)
    matches = list(re.finditer(rf"^{key}\s+{cells}$", block, re.MULTILINE))
    _require(len(matches) == 1, "ambiguous_or_missing_amount")
    return tuple(Decimal(_compact(v).replace(",", "")) for v in matches[0].groups())


def _summary_tables(edition, pages):
    section = 2 if edition.symbol == "600978.SH" else 3
    text = "\n".join(pages[p] for p in edition.table_pages)
    parts = re.split(rf"(?m)^{section}\.([12]) *(?=近|报告期分季度)", text)
    _require(parts[1::2] == ["1", "2"], "wrong_summary_section")
    _, _, annual, _, quarters = parts
    head = _ANNUAL_HEAD
    if edition.symbol == "600086.SH":
        head += "调整后调整前调整后调整前"
    _require(
        _compact(annual.partition("总资产")[0]) == head
        and _compact(quarters.partition("营业收入")[0]) == _QUARTER_HEAD,
        "wrong_summary_header",
    )
    values = {}
    for field, label in _SUMMARY_LABELS.items():
        peers, places = 3, 2
        if edition.symbol == "600086.SH":
            peers = 5  # 2019 and 2018 each have before/after columns.
            if field == "adjusted_parent_profit":
                places = 1
        elif edition.symbol == "600677.SH" and field in {
            "parent_holder_net_profit", "adjusted_parent_profit", "parent_equity", "basic_eps",
        }:
            peers = 2  # Blank change column, both surrounding years present.
        if field == "basic_eps" and edition.symbol != "600978.SH":
            places = 4
        values[field], = _summary_amounts(annual, label, places=places, peers=peers)
    deltas = {}
    for field, label in _FLOW_LABELS.items():
        if field == "adjusted_parent_profit":
            label = label.replace("损益的", "损益后的")
        deltas[field] = sum(_summary_amounts(quarters, label)) - values[field]
    return values, deltas


def _verify_summary(symbol, pages):
    edition = _edition(symbol)
    _require(set(pages) == {1, 2, *edition.table_pages}, "wrong_summary_pages")
    pages = {
        p: "\n".join(line.strip() for line in normalize("NFKC", text).replace("‐", "-").splitlines()
                     if line.strip())
        for p, text in pages.items()
    }
    cover = {"600086.SH": "公司代码:600086公司简称:退市金钰", "600978.SH": "1"}.get(symbol, "")
    _require(_compact(pages[1]) == f"{cover}{edition.issuer}2020年年度报告摘要")
    disclosure = _compact(pages[2])
    auditor = edition.auditor + "会计师事务所(特殊普通合伙)"
    _require(
        f"{auditor}为本公司出具了{edition.opinion}的审计报告" in disclosure,
        "wrong_audit_opinion",
    )
    # 400098 is the transfer-board code printed in the filing, not an A-share universe key.
    _require({
        "600086.SH": "A股上海证券交易所退市金钰600086",
        "600677.SH": "A股全国中小企业股份转让系统管理的两网和退市公司板块400098*ST航通",
        "600978.SH": "公司尚无法追溯重述前期报表",
    }[symbol] in disclosure)
    values, deltas = _summary_tables(edition, pages)
    return dict(
        issuer=edition.issuer, document_kind="annual_summary", table_pages=edition.table_pages,
        audit_opinion=edition.opinion, auditor=auditor, currency="CNY", unit="元", eps_unit="元/股",
        amounts=values, quarter_sum_minus_annual=deltas,
        inconsistent_fields=[field for field, delta in deltas.items() if delta],
        prior_restatement_unavailable="公司尚无法追溯重述前期报表" in disclosure,
        independent_confirmation=False, full_statements=False,
    )


def parse_summary(symbol: str, body: bytes) -> dict:
    """Verify the pinned edition before PDF parsing. Retain inconsistent sums as diagnostics."""
    edition = _edition(symbol)
    _require(
        type(body) is bytes and len(body) == edition.size <= annual_report_text.MAX_BYTES
        and body.startswith(b"%PDF-") and b"%%EOF" in body[-1024:]
        and sha256(body).hexdigest() == edition.sha256,
        "unreviewed_summary",
    )
    try:
        reader = PdfReader(BytesIO(body))
        _require(not reader.is_encrypted and len(reader.pages) == edition.page_count,
                 "wrong_filing_extent")
        pages = {p: reader.pages[p - 1].extract_text() for p in (1, 2, *edition.table_pages)}
    except ArchiveError:
        raise
    except Exception:
        raise ArchiveError("unreadable_filing") from None
    return _verify_summary(symbol, pages)
