"""First-edition FY25 issuer statements for the three same-day profit disputes."""

import re
from dataclasses import dataclass
from decimal import Decimal, localcontext
from hashlib import sha256
from io import BytesIO
from unicodedata import normalize

import httpx
from pypdf import PdfReader

from app.data_sources import cninfo_annual as cn, issuer_filing as pdf
from app.data_sources.annual_report_text import ReportError

YEAR = 2025
MAX_BYTES = 20_000_000


@dataclass(frozen=True, slots=True)
class Edition:
    catalogue: int
    day: str
    article: str

    @property
    def url(self):
        return f"{cn.HOST}finalpage/{self.day}/{self.article}.PDF"


EDITIONS = {
    "000520.SZ": Edition(37174, "2026-04-29", "1225252014"),
    "600354.SH": Edition(37456, "2026-04-30", "1225262857"),
    "603828.SH": Edition(37618, "2026-04-28", "1225222915"),
}


def verify_payload(body, symbol):
    if symbol not in EDITIONS:
        raise pdf.FilingError("unexpected_issuer")
    if (
        type(body) is not bytes or len(body) > MAX_BYTES or not body.startswith(b"%PDF-")
        or b"%%EOF" not in body[-1024:]
    ):
        raise pdf.FilingError("invalid_pdf")
    if sha256(body).hexdigest() != _LAYOUTS[symbol].digest:
        raise pdf.FilingError("unverified_edition")


def fetch(symbol):
    if symbol not in EDITIONS:
        raise pdf.FilingError("unexpected_issuer")
    url = EDITIONS[symbol].url
    headers = {
        **cn.HEADERS, "Referer": pdf.check("cninfo", url),
        "Accept-Encoding": "identity", "Accept": "application/pdf",
    }
    try:
        with httpx.stream(
            "GET", url, headers=headers, timeout=35, follow_redirects=False,
        ) as response:
            if response.status_code != 200:
                raise pdf.FilingError(f"http_{response.status_code}")
            if str(response.url) != url:
                raise pdf.FilingError("unexpected_url")
            if response.headers.get("content-encoding", "identity") != "identity":
                raise pdf.FilingError("invalid_encoding")
            mime = response.headers.get("content-type", "").split(";")[0].strip().lower()
            if mime not in ("application/pdf", "application/octet-stream"):
                raise pdf.FilingError("unexpected_content_type")
            length = response.headers.get("content-length")
            if length is not None and (
                not re.fullmatch("[0-9]{1,10}", length) or not 0 < int(length) <= MAX_BYTES
            ):
                raise pdf.FilingError("invalid_length")
            data = bytearray()
            for chunk in response.iter_raw(chunk_size=65536):
                if len(data) + len(chunk) > MAX_BYTES:
                    raise pdf.FilingError("oversize")
                data.extend(chunk)
            if length is not None and int(length) != len(data):
                raise pdf.FilingError("truncated")
            body = bytes(data)
            verify_payload(body, symbol)
            return body
    except httpx.HTTPError:
        raise pdf.FilingError("network_error") from None


@dataclass(frozen=True, slots=True)
class Layout:
    issuer: str
    identity: int
    header: int
    currency: int
    pages: int
    digest: str


@dataclass(frozen=True, slots=True)
class Pair:
    current: Decimal | None
    prior: Decimal | None


@dataclass(frozen=True, slots=True)
class Statement:
    symbol: str
    year: int
    issuer: str
    pdf_sha256: str
    unit: str
    currency: str
    identity_page: int
    header_page: int
    values_page: int
    currency_page: int
    profit_total: Pair
    income_tax_expense: Pair
    net_profit: Pair
    continuing_profit: Pair
    discontinued_profit: Pair
    parent_holder_net_profit: Pair
    minority_profit: Pair
    ownership_sum_verified: bool


# Restrict interpretation to the independently inspected, first-published layouts.
_LAYOUTS = {
    "000520.SZ": Layout(
        "凤凰航运(武汉)股份有限公司", 6, 75, 94, 161,
        "d8f592fb5246853c906b22b7e4b7dc246ef11f738c36ff6e1234f395faf69319",
    ),
    "600354.SH": Layout(
        "甘肃省敦煌种业集团股份有限公司", 1, 51, 51, 167,
        "adbb0debc5d15d7ec7aeda7d1dbe28414d754b430997d16133120c1a88e2888e",
    ),
    "603828.SH": Layout(
        "苏州柯利达装饰股份有限公司", 1, 86, 86, 228,
        "aae5880bad6d57eda90c7d7a9bb9d5f1b1dec6c71f449d23d08c101e971fea24",
    ),
}
_NUMBER = r"-?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)\.[0-9]{2}"
_PAIR = re.compile(rf"(?<!\S)({_NUMBER})\s+({_NUMBER})(?!\S)")
_LOSS = r'\(净亏损以["“]-["”]号填列\)'
_ROW = (
    ("四、利润总额", r'\(亏损总额以["“]-["”]号填列\)'),
    ("减:所得税费用", r"(?:附注七、76)?"),
    ("五、净利润", _LOSS),
    ("(一)按经营持续性分类", ""),
    ("1.持续经营净利润", _LOSS),
    ("2.终止经营净利润", _LOSS),
    ("(二)按所有权归属分类", ""),
    ("1.归属于母公司股东的净利润", rf"(?:{_LOSS})?"),
    ("2.少数股东损益", rf"(?:{_LOSS})?"),
    ("六、其他综合收益的税后净额", ""),
)


def _lines(text):
    text = normalize("NFKC", text).replace("−", "-").replace("—", "-")
    return [line.strip() for line in text.splitlines() if line.strip()]


def _compact(text):
    return "".join(text.split())


def _cells(rows, symbol):
    positions = []
    for start, _ in _ROW:
        hits = [i for i, row in enumerate(rows) if _compact(row).startswith(start)]
        if len(hits) != 1 or positions and hits[0] <= positions[-1]:
            raise ReportError("unverified_profit_rows")
        positions.append(hits[0])
    values = []
    for (start, suffix), a, b in zip(_ROW[:-1], positions[:-1], positions[1:], strict=True):
        text = " ".join(rows[a:b])
        columns = _PAIR.search(text)
        if not re.fullmatch(re.escape(start) + suffix, _compact(_PAIR.sub("", text, count=1))):
            raise ReportError("unverified_profit_label")
        if start.endswith("分类"):
            if columns:
                raise ReportError("amount_on_section_heading")
            continue
        if columns is None:
            # A printed blank must not be inferred from an absent row or populated by zero.
            minority_blank = start == "2.少数股东损益" and symbol == "000520.SZ"
            if start != "2.终止经营净利润" and not minority_blank:
                raise ReportError("missing_profit_pair")
            values.append(Pair(None, None))
        else:
            if max(map(len, columns.groups())) > 28:
                raise ReportError("invalid_amount")
            values.append(Pair(*(Decimal(x.replace(",", "")) for x in columns.groups())))
    return values


def _statement(symbol, spec, pages):
    title = spec.issuer + "2025年年度报告"
    cover = _compact(pages[1])
    profile = _compact(pages[spec.identity])
    if (
        title not in cover or re.search("更正|补充|修订|摘要|修正|更新版", cover)
        or not re.search(rf"(?:公司|股票|证券)代码:?{symbol[:6]}(?![0-9])", profile)
    ):
        raise ReportError("wrong_issuer_or_report")
    first, last = pages[spec.header], pages[spec.header + 1]
    if any(title not in _compact(page) for page in (first, last)):
        raise ReportError("foreign_statement_page")
    lines = _lines(first)
    start = [i for i, line in enumerate(lines) if _compact(line) in ("合并利润表", "3、合并利润表")]
    if len(start) != 1:
        raise ReportError("missing_consolidated_statement")
    table = _compact("".join(lines[start[0] + 1:]))
    if symbol.endswith(".SZ"):
        heading = "单位:元项目2025年度2024年度"
        if "本公司以人民币为记账本位币。" not in _compact(pages[spec.currency]):
            raise ReportError("unverified_currency")
    else:
        heading = "2025年1-12月单位:元币种:人民币项目附注2025年度2024年度"
    rest = table[len(heading):] + _compact(last)
    if (
        not table.startswith(heading + "一、营业总收入")
        or re.search(r"母公司利润表|调整前|调整后|重述|单位:|币种:", rest)
    ):
        raise ReportError("wrong_columns_or_unit")
    values = _cells(_lines(last), symbol)
    total, tax, net, continuing, discontinued, parent, minority = values
    with localcontext() as ctx:
        ctx.prec = 48
        for name in ("current", "prior"):
            income = getattr(net, name)
            if getattr(total, name) - getattr(tax, name) != income:
                raise ReportError("conflicting_profit_tax")
            for base, extra in ((continuing, discontinued), (parent, minority)):
                subtotal = getattr(base, name)
                if (amount := getattr(extra, name)) is not None:
                    subtotal += amount
                if subtotal != income:
                    raise ReportError("conflicting_profit_split")
    return Statement(
        symbol, YEAR, spec.issuer, spec.digest, "元", "人民币", spec.identity, spec.header,
        spec.header + 1, spec.currency, *values, minority.current is not None,
    )


def verify(body: bytes, symbol: str) -> Statement:
    """Bind tightly to the already archived PDF. Never take an amount from a vendor."""
    try:
        verify_payload(body, symbol)
        spec = _LAYOUTS[symbol]
        document = PdfReader(BytesIO(body))
        if document.is_encrypted or len(document.pages) != spec.pages:
            raise ReportError("unexpected_pdf")
        pages = {}
        for i in {1, spec.identity, spec.header, spec.header + 1, spec.currency}:
            text = document.pages[i - 1].extract_text(extraction_mode="layout")
            if not text.strip() or len(text.encode("utf-8")) > 100_000:
                raise ReportError("unreadable_page")
            pages[i] = normalize("NFKC", text)
    except pdf.FilingError as exc:
        raise ReportError(exc.reason) from None
    except ReportError:
        raise
    except Exception:
        raise ReportError("unreadable_pdf") from None
    return _statement(symbol, spec, pages)
