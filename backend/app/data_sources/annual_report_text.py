"""Conservative extraction of the three-year table in issuer annual report summaries.

The caller must check the external notice, original document identity and timing.
An unlabelled replacement PDF cannot be identified from its text alone.
"""

import re
from dataclasses import dataclass
from decimal import Decimal, localcontext
from io import BytesIO
from itertools import pairwise
from typing import NamedTuple
from unicodedata import normalize

from pypdf import PdfReader

MAX_BYTES = 8_000_000
# A verified annual summary can run beyond forty pages. Keep the same byte
# and extracted-text ceilings and require the cover and the dedicated table.
MAX_PAGES = 120
MAX_TEXT = 1_000_000
_REQUIRED = ("revenue", "parent_holder_net_profit", "act_cash_flow_net")
_CHECK_CHANGE = (*_REQUIRED, "adjusted_parent_profit")
_LABELS = {
    "营业收入": "revenue",
    "归属于上市公司股东的净利润": "parent_holder_net_profit",
    "归属于母公司股东的净利润": "parent_holder_net_profit",
    "经营活动产生的现金流量净额": "act_cash_flow_net",
    "经营活动产生的现金流净额": "act_cash_flow_net",
    "归属于上市公司股东的扣除非经常性损益的净利润": "adjusted_parent_profit",
    "归属于母公司股东的扣除非经常性损益的净利润": "adjusted_parent_profit",
    "归属于上市公司股东的扣除非经常性损益后的净利润": "adjusted_parent_profit",
    "扣除非经常性损益后归属于上市公司股东的净利润": "adjusted_parent_profit",
    "归属于上市公司股东的净资产": "parent_equity",
    "总资产": "assets_total",
    "资产总额": "assets_total",
    "基本每股收益(元/股)": "basic_eps",
    "基本每股收益(元/股)[注]": "basic_eps",
    "基本每股收益": "basic_eps",
    "基本每股收益/亏损": "basic_eps",
    "加权平均净资产收益率": "weighted_roe",
    "加权平均净资产收益率(%)": "weighted_roe",
    "净资产收益率(加权平均)": "weighted_roe",
}
_LABELS.update({
    k + f"({unit})": v for k, v in _LABELS.items() if v not in ("weighted_roe", "basic_eps")
    for unit in ("元", "千元")
})
_SECTION = re.compile(r"近[3三]年的?主要会计数据和财务指标")
_SUMMARY = r"(?:年年度报告摘要|年度报告摘要|年年度报告\(摘要\)|年年度报告_摘要|年年报摘要|年报摘要)"
_TITLE = re.compile(r"(?<![0-9])([0-9]{4})" + _SUMMARY)
_REVISION = re.compile("修订|更正|修正|修改|更新|调整版|补充|取消|撤回|作废|重述|勘误|撤销")
_INDIRECT = re.compile(rf"关于.{{0,80}}{_SUMMARY}|{_SUMMARY}的?公告|代为披露|附属公司|子公司")
_OTHER_BASIS = re.compile(
    r"单体(?:报表|口径|财务|会计)|个别报表|非合并|母公司(?:报表|口径|财务|单独|个别)|"
    r"(?:剔除|不含|不包括|扣除)(?:集团内|下属|本集团)?(?:子公司|财务公司|金融业务)|"
    r"普通股股东口径|国际(?:会计|财务报告)|香港财务报告|境外准则|不适用中国企业会计准则|"
    r"IFRS|USGAAP", re.IGNORECASE,
)
_END = re.compile(
    r"分季度|各季度|第一季度|股本及股东|股东情况|^3\.2|^注[0-9]*:|^\[注\]|^会计政策变更的原因|"
    r"^报告期末公司前三年主要会计数据和财务指标的说明$|"
    r"^2\.1\.1本期“归属于上市公司股东的净利润”"
)
_YEAR = re.compile(r"(?<![0-9])([0-9]{4})\s*年")
_UNIT = re.compile(r"\(?(?:单位:?)?(?:人民币)?(千元|元)(?:[,;]?币种:人民币)?\)?")
_HEADER_PART = re.compile(
    r"(?:项目|12月31日|日|年|上年|比上年?|同期|期|末|减|增减|\(%?\)?|%\)|\)|"
    r"调整前|调整后|重述前|重述后|\(调整后\))+"
)
_CHANGE = re.compile(
    r"本\s*[年期]\s*末?\s*(?:比|$|(?=[0-9]{4}\s*年))|同比增减|增减变动|变化|"
    r"比上年同期增减|比年初数增减"
)
_NUMBER = re.compile(r"[+-]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?")
_FRAGMENT = re.compile(
    r"(?<!\S)(?:[+\-]?[0-9][0-9,.]*(?:\s*%)?|\([0-9][0-9,.]*%?\)|\.[0-9]{1,2}|[-—]+|不适用|/"
    r"|(?:减少|增加|下降|上升)\s*[0-9.]+\s*(?:个百分点)?)(?=\s|$)"
)


class ReportError(ValueError):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True, slots=True)
class Report:
    symbol: str
    year: int
    revenue: Decimal
    parent_holder_net_profit: Decimal
    act_cash_flow_net: Decimal
    pagenos: dict[str, tuple[int, ...]]
    prior: dict[int, dict[str, Decimal]]
    basic_eps: Decimal | None = None
    assets_total: Decimal | None = None
    parent_equity: Decimal | None = None
    weighted_roe: Decimal | None = None  # percentage points as printed
    adjusted_parent_profit: Decimal | None = None


class _Line(NamedTuple):
    page: int
    text: str
    compact: str


def _separate_note(page, text):
    """Keep a raised footnote digit apart from cents when layout merges both."""
    matches = list(re.finditer(r"(?m)(?<!\S)([0-9][0-9,]*\.[0-9]{2})([1-9])、[ \t]*$", text))
    if len(matches) != 1:
        return text
    match = matches[0]
    amount, marker = match.groups()
    if not re.search(rf"(?m)^\s*注[:：]\s*{marker}、", text):
        return text
    spans = []

    def visit(value, cm, tm, _font, size):
        if value.strip():
            plain = cm == [1, 0, 0, 1, 0, 0] and tm[:4] == [1, 0, 0, 1]
            spans.append((value.strip() if plain else "", tm[4], tm[5], size))

    page.extract_text(visitor_text=visit)
    if sum(v == amount for v, *_ in spans) != 1:
        return text
    for (v, x, y, size), (n, nx, ny, ns), (punct, px, py, ps) in zip(
        spans, spans[1:], spans[2:], strict=False,
    ):
        if (
            (v, n, punct) == (amount, marker, "、")
            and x < nx < px <= nx + size and 0 < max(ns, ps) < size
            and y < min(ny, py) <= max(ny, py) < y + size
        ):
            # Only whitespace is inserted. The original page and all glyphs remain.
            return text[:match.start(2)] + "\n" + text[match.start(2):]
    return text


def extract(body: bytes) -> str:
    """Keep physical page breaks and widen layout spacing to separate adjacent amounts."""
    if type(body) is not bytes or len(body) > MAX_BYTES or not body.startswith(b"%PDF-"):
        raise ReportError("invalid_pdf")
    try:
        reader = PdfReader(BytesIO(body))
        if reader.is_encrypted:
            raise ReportError("encrypted_pdf")
        count = len(reader.pages)
        if not 1 <= count <= MAX_PAGES:
            raise ReportError("page_limit")
        size, pages = count - 1, []
        for page in reader.pages:
            text = page.extract_text(extraction_mode="layout", layout_mode_scale_weight=2.3)
            if "\f" in text:
                raise ReportError("unreadable_page")
            text = _separate_note(page, text)
            if not text.strip():
                contents = page.get_contents()
                if contents is not None and contents.get_data().strip():
                    raise ReportError("unreadable_page")
            size += len(text.encode("utf-8"))
            if size > MAX_TEXT:
                raise ReportError("text_limit")
            pages.append(text)
        if not any(p.strip() for p in pages):
            raise ReportError("empty_pdf")
        return "\f".join(pages)
    except ReportError:
        raise
    except Exception:
        raise ReportError("unreadable_pdf") from None


def _compact(text):
    return re.sub(r"\s+", "", text)


def _check_running_titles(pages, symbol, year):
    """Reject an unrelated or revised running title, even after an original cover."""
    cover = _compact(pages[0])
    if re.search(r"本(?:文件|报告|公告)(?:系|为|是)(?:对原报告的)?(?:更正|修订|修正|补充)", cover):
        raise ReportError("revised_document")
    for match in _TITLE.finditer(cover):
        if match[1] == str(year) and _REVISION.match(cover[match.end():].lstrip("([【:、")):
            raise ReportError("revised_document")
    for page in pages[1:]:
        top = [_compact(x) for x in page.splitlines() if x.strip()][:4]
        for i, line in enumerate(top[:3]):
            if re.match(r"^(?:公司(?:A股)?|股票|证券)代码:?[0-9]{6}", line):
                code = re.search(r"[0-9]{6}", line)
                if code[0] != symbol[:6]:
                    raise ReportError("wrong_issuer")
            pair = "".join(top[i:i+2])
            match = _TITLE.search(pair)
            if not match or match.start() >= len(line):
                continue
            suffix = pair[match.end():].lstrip("([【:、")
            if _REVISION.match(suffix) or _REVISION.search(pair[:match.start()]):
                raise ReportError("revised_document")
            if match[1] != str(year):
                raise ReportError("wrong_report")
            issuer = re.fullmatch(
                r"[\u4e00-\u9fffA-Za-z()]{2,50}股份有限公司", pair[:match.start()],
            )
            if issuer and issuer[0] not in cover:
                raise ReportError("wrong_issuer")


def _restatement_note(text):
    # Include the caption and text below the table, not only its numeric rows.
    # The mandatory yes/no template alone is not an affirmative answer.
    body = _compact(normalize("NFKC", text))
    question = r"(?:公司)?是否需?(?:追溯调整或)?重述以前年度会计数据[:?]?"
    if re.search(question + r"(?:[√☑✓\uf052]是|是(?!否))", body):
        return True
    body = re.sub(question, "", body)
    return bool(re.search(
        r"重述[前后]|(?:财务数据|比较报表|比较数据|上年|上期|前期|可比数据|往年)"
        r"[^。;?]{0,48}(?:已|进行了|经|予以|作了)?(?:追溯调整|追溯重述|重新表述|已重述)|"
        r"(?:追溯调整|追溯重述|重新表述|已重述)[^。;?]{0,32}(?:往年|上年|上期|比较|前期)",
        body,
    ))


def _check_title(head, year):
    if _REVISION.search(head):
        raise ReportError("revised_document")
    if _INDIRECT.search(head):
        raise ReportError("indirect_disclosure")
    if set(_TITLE.findall(head)) != {str(year)}:
        raise ReportError("wrong_report")


def _identity(cover, symbol, year, pages):
    if (
        type(symbol) is not str or not re.fullmatch(r"(?:6[0-9]{5}\.SH|[03][0-9]{5}\.SZ)", symbol)
        or type(year) is not int or not 2016 <= year <= 2025
    ):
        raise ReportError("invalid_scope")
    lines = [r for r in cover.splitlines() if r.strip()]
    if not lines:
        raise ReportError("wrong_report")
    # A separate stock-code line adjacent to the year must not form a
    # ten-digit token. A labelled code is still required below.
    lines = [r for r in lines if _compact(r) != symbol[:6]]
    if (
        lines and re.fullmatch(rf"{year}{_SUMMARY}1", _compact(lines[0]))
        and any(_TITLE.search(_compact(r)) for r in lines[1:])
    ):
        lines = lines[1:]
    cover = "\n".join(lines)
    head = _compact(cover).split("重要提示", 1)[0][:1300]
    _check_title(head, year)
    # The title may wrap onto a second line. Do not accept a longer document name
    # merely because it begins with one of the supported summary labels.
    length, ends = 0, set()
    for line in cover.splitlines():
        length += len(_compact(line))
        ends.add(length)
        if length >= len(head):
            break
    if not all(
        match.end() in ends or head[match.end():] in ("", "一", "一、", "第一节")
        for match in _TITLE.finditer(head)
    ):
        raise ReportError("wrong_report")
    fields = re.findall(
        r"(?:公司(?:A股)?|股票|证券)代码:?([0-9]{6}(?:[,、][0-9]{6})*)(?![0-9])", head,
    )
    codes = {code for field in fields for code in re.split("[,、]", field)}
    other = "9" if symbol.endswith(".SH") else "2"
    # A stock profile may be the only labelled stock code. Bond IDs on the cover
    # are accepted only if both the stock profile and the bond table corroborate them.
    profile = _compact(cover).partition("公司简介")[2][:400]
    stocks = set(re.findall(r"股票简称.{1,32}?股票代码:?([0-9]{6})(?![0-9])", profile))
    if not codes and not stocks and len(pages) >= 2 and "重要提示" not in _compact(cover):
        # A separate title sheet is acceptable only if the next sheet has
        # the identical issuer and title, a labelled code and a stock profile.
        follow = _compact(pages[1])
        titles = re.findall(rf"([\u4e00-\u9fff()A-Za-z]{{2,40}}股份有限公司){year}{_SUMMARY}", head)
        if len(set(titles)) == 1 and titles[0] in follow[:400]:
            _check_title(follow.split("重要提示", 1)[0][:1300], year)
            codes = set(re.findall(r"证券代码:?([0-9]{6})(?![0-9])", follow[:400]))
            stocks = set(re.findall(
                r"股票简称.{1,32}?股票代码:?([0-9]{6})(?![0-9])",
                follow.partition("公司简介")[2][:400],
            ))
            if codes != stocks or stocks != {symbol[:6]}:
                raise ReportError("wrong_issuer")
    if stocks and symbol[:6] not in stocks:
        raise ReportError("wrong_issuer")
    if not codes and not re.search(r"(?:公司|股票|证券)代码", head):
        codes = stocks
    extra = {c for c in codes | stocks if c != symbol[:6] and not c.startswith(other)}
    if extra and stocks == {symbol[:6]} and symbol.endswith(".SZ"):
        bonds = "".join(map(_compact, pages)).partition("债券名称债券简称债券代码")[2][:5000]
        bond_pattern = r"证券代码:?(1[0-9]{5})证券简称:?([0-9]{2}[\u4e00-\u9fff]{1,8}[0-9]{2})"
        for code, name in re.findall(bond_pattern, head):
            if name + code in bonds:
                extra.discard(code)
    if symbol[:6] not in codes or extra:
        raise ReportError("wrong_issuer")


def _title_height(rows, index, year):
    """Only strip complete page headings, including a title wrapped over two rows."""
    heading = ""
    for height, line in enumerate(rows[index:index + 2], 1):
        boundary = len(heading)
        heading += _compact(line)
        match = _TITLE.search(heading)
        if match and (height == 1 or match.start() < boundary):
            _check_title(heading, year)
            if match.end() != len(heading):
                return 0
            following = index + height
            if following < len(rows) and _REVISION.match(_compact(rows[following]).lstrip("(")):
                raise ReportError("revised_document")
            return height
    return 0


def _table(text, symbol, year):
    if type(text) is not str or not text.strip() or len(text) > MAX_TEXT:
        raise ReportError("invalid_text")
    try:
        if len(text.encode("utf-8")) > MAX_TEXT:
            raise ReportError("text_limit")
    except UnicodeError:
        raise ReportError("invalid_text") from None
    pages = normalize("NFKC", text).replace("−", "-").rstrip("\f").split("\f")
    if len(pages) > MAX_PAGES:
        raise ReportError("page_limit")
    _identity(next((p for p in pages if p.strip()), ""), symbol, year, pages)
    _check_running_titles(pages, symbol, year)
    # A separately paginated cover can put all printed folios one behind.
    # Infer that offset only from several adjacent matching page footers.
    footers = [_compact(p.rstrip().splitlines()[-1]) if p.strip() else "" for p in pages]
    offset_footers = set()
    for suffix in ("", "/"+str(len(pages)), "/"+str(len(pages)-1)):
        hits = {j for j, label in enumerate(footers) if j > 0 and label == str(j)+suffix}
        if len(hits) >= 3:
            offset_footers.update(j for j in hits if j-1 in hits or j+1 in hits)
    lines = []
    for i, page in enumerate(pages, 1):
        rows = [line for line in page.splitlines() if line.strip()]
        skip_until = 0
        for j, line in enumerate(rows):
            if j < skip_until:
                continue
            compact = _compact(line)
            if j in (0, len(rows) - 1) and compact in (str(i), f"{i}/{len(pages)}"):
                continue
            if j == len(rows)-1 and i-1 in offset_footers:
                continue
            if j < 3 and re.fullmatch(rf"{year}{_SUMMARY}{i}", compact):
                continue
            if j < 3 and re.fullmatch(
                rf"[\u4e00-\u9fff()A-Za-z]{{2,50}}股份有限公司{year}年年度报告", compact,
            ) and compact.partition(str(year))[0] in _compact(pages[0]):
                continue
            if j < 3 and (height := _title_height(rows, j, year)):
                skip_until = j + height
                continue
            lines.append(_Line(i, line, compact))
    starts = [
        i for i, row in enumerate(lines)
        if _SECTION.search(row.compact) or (
            i and row.compact == "1、主要会计和财务指标"
            and lines[i - 1].compact == "(二)会计数据和财务指标摘要"
        )
    ]
    if len(starts) != 1:
        raise ReportError("ambiguous_table")
    lead = "".join(r.compact for r in lines[max(0, starts[0]-2):starts[0]+1])
    caption = lines[starts[0]].compact
    if re.search("母公司|单体|非合并|不含|不包括|剔除", caption) or _OTHER_BASIS.search(lead):
        raise ReportError("unverified_scope")
    if re.search("单位|币种|美元|港元|外币|人民币|千元|万元|亿元", caption):
        raise ReportError("unverified_unit")
    if re.search("更正|修订|修正|勘误", caption):
        raise ReportError("revised_document")
    tail = lines[starts[0] + 1:]
    boundary = next((i for i, r in enumerate(tail) if _END.search(r.compact)), None)
    if boundary is None and len(tail) > 100:
        raise ReportError("missing_table_end")
    block = tail[:boundary]
    if len(block) > 100 or any(len(r.text) > 2000 for r in block):
        raise ReportError("table_limit")
    if _OTHER_BASIS.search("".join(r.compact for r in block)):
        raise ReportError("unverified_scope")
    return block


def _year_heading(row):
    if not _YEAR.search(row.text) or re.match(r"^[0-9]{4}年起首次执行", row.compact):
        return False
    # Years in dividend / restatement notes are not annual data headings.
    return not re.search(
        r"说明:|备注:|[。;,]|本公司|会计准则|财政部|限制性股票|年度基本每股收益", row.compact,
    )


def _table_unit(block, verified_unit=None):
    if verified_unit not in (None, "万元", "百万元"):
        raise ReportError("unverified_unit")
    units = set()
    started = False
    for pos, row in enumerate(block):
        if re.search(r"^母公司|母公司(?:报表|口径|财务)|单体报表|非合并口径", row.compact):
            raise ReportError("unverified_scope")
        if _year_heading(row):
            started = True
        if (started and row.compact == "(人民币元)" and pos
                and "每股收益" in block[pos-1].compact):
            continue
        if not started and row.compact == "除特别注明外,金额单位为人民币百万元。":
            units.add("百万元")
        elif re.match(r"^主要会计数据\(单位:元\)[0-9]{4}年", row.compact):
            units.add("元")
        elif verified_unit and not started and row.compact == f"单位:{verified_unit}币种:人民币":
            units.add(verified_unit)
        elif (m := _UNIT.fullmatch(row.compact)) and (
            row.compact.startswith("(") == row.compact.endswith(")")
        ):
            if started and row.compact in ("(元)", "(千元)"):
                continue  # continuation of an individual row label
            if started and m[1] not in units:
                raise ReportError("unverified_unit")
            units.add(m[1])
        elif re.search(
            r"^单位|万元|(?<![0-9])亿元|美元|港元|外币|币种:(?!人民币)", row.compact,
        ):
            raise ReportError("unverified_unit")
    if len(units) > 1 or verified_unit and units != {verified_unit}:
        raise ReportError("unverified_unit")
    return next(iter(units), None)


class _Layout(NamedTuple):
    count: int
    change: int
    year_end: bool
    prior: int | None = None


def _after_first(rows, columns, change, year_end):
    """A split YoY heading can have a pair under either or both past years."""
    marks = [
        (m.start(), m[1]) for r in rows
        for m in re.finditer(r"(?<!\()(?:调整|重述)([前后])", r.text)
    ]
    current, recent, old = (x for x, _ in columns)
    found = set()
    if len(marks) not in (2, 4):
        raise ReportError("ambiguous_adjustment")
    for (a, first), (b, second) in zip(marks[::2], marks[1::2], strict=True):
        if (first, second) != ("后", "前"):
            raise ReportError("ambiguous_adjustment")
        if current < a <= recent < b < change:
            found.add("recent")
        elif change < a <= old < b:
            found.add("old")
        else:
            raise ReportError("ambiguous_adjustment")
    if not marks or len(found) * 2 != len(marks):
        raise ReportError("ambiguous_adjustment")
    return _Layout(4 + len(found), 3 if "recent" in found else 2, year_end, 1)


def _before_first(rows, columns, change, year_end, adjusted):
    """The first pair must straddle last year's column, never the current one."""
    marks = [
        m.start() for row in rows for m in re.finditer(r"(?:调整|重述)[前后]", row.text)
    ]
    current, recent = columns[0][0], columns[1][0]
    if len(marks) != len(adjusted) or not (
        current < marks[0] <= recent < marks[1] < change
        and marks[1] < marks[2] and recent + change < 2 * marks[2]
    ):
        raise ReportError("ambiguous_adjustment")
    if len(columns) == 3:
        old = columns[2][0]
        if 2 * marks[2] >= change + old or (
            len(marks) == 5 and not max(change, marks[2]) < marks[3] <= old < marks[4]
        ):
            raise ReportError("ambiguous_adjustment")
    elif marks[2] - change >= change - recent:
        raise ReportError("ambiguous_adjustment")
    return _Layout(len(columns) + 2 + (len(marks) == 5), 3, year_end)


def _layout(rows, year):
    # Occasional PDF text layers split a four-digit year within a single cell.
    rows = [r._replace(text=re.sub(
        r"(?<![0-9])(20) +([0-9]{2})(?=\s*年)", r"\1\2", r.text,
    )) for r in rows]
    columns = sorted(
        (m.start(), int(m[1])) for row in rows for m in _YEAR.finditer(row.text)
    )
    header = "".join(r.compact for r in rows)
    header = header.replace("主要会计数据(单位:元)", "主要会计数据")
    if "减(%)(调整后)" in header and "调整后调整前" in header:
        header = header.replace("减(%)(调整后)", "减(%)")
    if header == f"本报告期末上年末增减变动{year - 2}年末":
        return _Layout(4, 2, True)
    years = [v for _, v in columns]
    if years not in ([year, year - 1, year - 2], [year, year - 1]):
        raise ReportError("ambiguous_columns")
    # A wrapped comparison heading still has to sit between the same year columns.
    change = [m.start() for row in rows if (m := _CHANGE.search(row.text.rstrip()))]
    if (
        len(change) != 1 or change[0] <= columns[1][0]
        or len(columns) == 3 and change[0] >= columns[2][0]
    ):
        raise ReportError("missing_comparison_column")
    caption = re.sub(
        r"主要会计数据|主要财务指标|项目|[0-9]{4}年(?:末|1-12月|12月31日?)?|"
        r"12月31日|日|(?:调整|重述)[前后]",
        "", header,
    )
    if not re.fullmatch(
        r"(?:本[年期]末?比上年(?:同期)?末?增减|增减变动|变化|同比增减|比上年同期增减|比年初数增减)"
        r"(?:\(%\))?",
        caption,
    ):
        raise ReportError("missing_comparison_column")
    adjusted = "".join(re.findall(r"(?:调整|重述)([前后])", header))
    year_end = bool(re.search(r"[0-9]{4}年(?:末|12月31)", header) or "12月31日" in header)
    if len(columns) == 2:
        if adjusted != "前后后" or not (
            header.count("年1-12月") == 2 or header.count("年12月31日") == 2
        ):
            raise ReportError("ambiguous_adjustment")
        return _before_first(rows, columns, change[0], year_end, adjusted)
    if adjusted in ("后前", "后前后前"):
        return _after_first(rows, columns, change[0], year_end)
    if adjusted not in ("", "前后后", "前后后前后"):
        raise ReportError("ambiguous_adjustment")
    if adjusted:
        return _before_first(rows, columns, change[0], year_end, adjusted)
    return _Layout(4, 2, year_end)


def _headers(block, year):
    # Distinct stock (year-end) and flow headers occur in many Shenzhen reports.
    groups = []
    for i, row in enumerate(block):
        if groups and row.compact == "追溯调整或重述原因:":
            block = block[:i]
            break
        if not _year_heading(row):
            continue
        if (
            not groups
            or sum(len(_YEAR.findall(block[j].text)) for j in (*groups[-1], i)) > 3
            or any(not _HEADER_PART.fullmatch(r.compact) for r in block[groups[-1][-1] + 1:i])
        ):
            groups.append([])
        groups[-1].append(i)
    if not groups:
        raise ReportError("missing_columns")
    for k, group in enumerate(groups):
        first, last = group[0], group[-1]
        if first and re.fullmatch(r"本[年期]末?(?:比(?:上年?)?)?", block[first - 1].compact):
            first -= 1
        elif (first >= 2 and block[first-1].compact == "比上"
              and block[first-2].compact in ("本年", "本期")):
            first -= 2
        stop = groups[k + 1][0] if k + 1 < len(groups) else len(block)
        start = last + 1
        while start < stop and _HEADER_PART.fullmatch(block[start].compact):
            start += 1
        yield block[start:stop], _layout(block[first:start], year)


def _parts(row):
    text = re.sub(r"(?<=%)(?:\(注\s*[0-9]+\)|注[0-9]+)(?=\s)", "", row.text)
    # A thousands-grouped amount may touch its CJK label. A plain digit could
    # be a note or a label suffix, so only separate explicit grouped amounts.
    text = re.sub(r"(?<=[\u4e00-\u9fff])(?=[+-]?[0-9]{1,3},[0-9]{3},[0-9]{3})", " ", text)
    cells = list(_FRAGMENT.finditer(text))
    if not cells:
        return row.compact, ()
    if _compact(_FRAGMENT.sub("", text[cells[0].start():])):
        return row.compact, ()
    label = _compact(text[:cells[0].start()])
    if label.endswith("(元)(注)"):
        label = label.removesuffix("(注)")
    return label, tuple((c.end(), _compact(c[0])) for c in cells)


def _rows(block):
    """Recognize complete labels even when their values appear between label fragments."""
    parts = [_parts(line) for line in block]
    # A continuation can turn an apparently statutory row into a sub-group
    # amount. Do not choose between an unqualified and a qualified duplicate.
    joined = "".join(part for part, _ in parts)
    for key, field in _LABELS.items():
        if field in _CHECK_CHANGE and re.search(
            re.escape(key) + r"\((?:不含|剔除|不包括|扣除|含财务|仅含|合并口径|母公司|分部)",
            joined,
        ):
            raise ReportError("ambiguous_profit_label" if field == "parent_holder_net_profit"
                              else "ambiguous_" + field + "_label")
    i = 0
    while i < len(block):
        label, best = "", None
        for j in range(i, min(i + 12, len(block))):
            piece, _ = parts[j]
            if not piece and i == j:
                break
            label += piece
            if not any(key.startswith(label) for key in _LABELS):
                break
            if label in _LABELS:
                best = _LABELS[label], j + 1, label
        if best is None:
            i += 1
            continue
        field, end, label = best
        cells = [p[1] for p in parts[i:end]]
        if (
            field == "parent_holder_net_profit" and end < len(parts)
            and re.match(r"^\((?:扣非|扣除|不含|剔除)", parts[end][0])
        ):
            raise ReportError("ambiguous_profit_label")
        if field == "weighted_roe":
            label_percent = "%" in "".join(p[0] for p in parts[i:end])
            first_cell = next((line[0][1] for line in cells if line), "")
            if not label_percent and not first_cell.endswith("%"):
                i = end
                continue
        yield field, cells, tuple(sorted({r.page for r in block[i:end]})), label
        i = end


def _cells(lines, count):
    # Cluster split amounts by their right edges. No line may contribute two fragments
    # to one cell. Require a distinct gap between columns before joining fragments.
    points = sorted(
        (edge, i, value) for i, line in enumerate(lines) for edge, value in line
    )
    if len(points) < count or any(len(line) > count for line in lines):
        raise ReportError("missing_cells")
    gaps = sorted(
        ((points[i][0] - points[i - 1][0], i) for i in range(1, len(points))), reverse=True,
    )
    if gaps[count - 2][0] <= 0 or (
        len(points) > count and gaps[count - 2][0] <= gaps[count - 1][0]
    ):
        raise ReportError("ambiguous_cells")
    breaks = [0, *sorted(i for _, i in gaps[:count - 1]), len(points)]
    values = []
    for left, right in pairwise(breaks):
        group = sorted((i, value) for _, i, value in points[left:right])
        if len({i for i, _ in group}) != len(group):
            raise ReportError("merged_columns")
        values.append("".join(value for _, value in group))
    return values


def _continued_cells(lines, count, change_column):
    # Layout width can change after a page break. Only reconstruct a row where every
    # incomplete monetary cell has exactly one continuation fragment on the next line.
    chunks = [[value for _, value in row] for row in lines if row]
    if len(chunks) < 2 or len(chunks[0]) != count:
        raise ReportError("ambiguous_continuation")
    cells = chunks[0]
    for parts in chunks[1:]:
        pending = [
            i for i, value in enumerate(cells) if i != change_column
            and (not _NUMBER.fullmatch(value) or not re.search(r"\.[0-9]{2}$", value))
        ]
        if len(parts) != len(pending):
            raise ReportError("ambiguous_continuation")
        for i, part in zip(pending, parts, strict=True):
            cells[i] += part
    if any(
        i != change_column and (
            not _NUMBER.fullmatch(value) or not re.search(r"\.[0-9]{2}$", value)
        )
        for i, value in enumerate(cells)
    ):
        raise ReportError("invalid_continuation")
    return cells


def _number(value, field, scale=0):
    if value.startswith("(") and value.endswith(")"):
        if not value[1:2].isdigit():
            raise ReportError("invalid_amount")
        value = "-" + value[1:-1]
    if field == "weighted_roe":
        value = value.removesuffix("%")
    if len(value) > 32 or not _NUMBER.fullmatch(value):
        raise ReportError("invalid_amount")
    amount = Decimal(value.replace(",", ""))
    places = 8 if field in ("basic_eps", "weighted_roe") else 2 + scale
    if amount.as_tuple().exponent < -places:
        raise ReportError("invalid_precision")
    return amount


def _values(field, lines, layout, spans_pages=False, scale=0):
    count, index = layout.count, layout.change
    cross_page = spans_pages and field in _CHECK_CHANGE and sum(bool(row) for row in lines) > 1
    cells = _continued_cells(lines, count, index) if cross_page else _cells(lines, count)
    current = _number(cells[0], field, scale)
    empty = ("-", "--", "—", "不适用")
    comparisons = {
        i: _number(value, field, scale) if value not in empty else None
        for i, value in enumerate(cells) if i not in (0, index)
    }
    prior, change = comparisons[layout.prior or index - 1], cells[index]
    if field in _CHECK_CHANGE and change not in (*empty, "/"):
        printed = _number(change, "weighted_roe")
        if not prior:
            raise ReportError("inconsistent_change")
        with localcontext() as context:
            context.prec = 48
            expected = (current - prior) * 100 / abs(prior)
            # Reports showing tenths round to the nearest 0.1 point.
            # Keep the tighter bound for other layouts.
            tolerance = Decimal("0.05" if printed.as_tuple().exponent == -1 else "0.02")
            if abs(printed - expected) > tolerance:
                raise ReportError("inconsistent_change")
    if index == 3 or layout.prior is not None:
        return current, None, None
    return current, prior, comparisons[3]


def _scale(field, label, table_unit):
    if field == "weighted_roe":
        return 0
    if field == "basic_eps":
        if not label.removesuffix("[注]").endswith("(元/股)") and table_unit != "元":
            raise ReportError("unverified_unit")
        return 0
    m = re.search(r"\((千元|元)\)$", label)
    unit = m[1] if m else table_unit
    if table_unit and unit != table_unit:
        raise ReportError("conflicting_unit")
    if not unit:
        raise ReportError("unverified_unit")
    return {"千元": 3, "万元": 4, "百万元": 6, "元": 0}[unit]


def parse_issuer(text: str, symbol: str, year: int) -> Report:
    """For a verified filing only, accept a sole explicit pre-table RMB scale."""
    block = _table(text, symbol, year)
    units = []
    for row in block:
        if _year_heading(row):
            break
        match = re.fullmatch(r"单位:(百万元|万元)币种:人民币", row.compact)
        if match:
            units.append(match[1])
    scale = units[0] if len(units) == 1 else None
    return _parse_block(block, symbol, year, scale, _restatement_note(text))


def parse(text: str, symbol: str, year: int, *, verified_unit=None) -> Report:
    """Return current CNY amounts. Comparative values are from this same document only."""
    block = _table(text, symbol, year)
    return _parse_block(block, symbol, year, verified_unit, _restatement_note(text))


def _parse_block(block, symbol, year, verified_unit, disclosed_restatement):
    table_unit = _table_unit(block, verified_unit)
    restated = disclosed_restatement or any(
        row.compact == "是" or re.search(
            r"调整前|调整后|重述前|重述后|重组后同口径|追溯调整或重述原因|[√☑✓\uf052]是",
            row.compact,
        ) for row in block
    )
    values, pagenos, prior = {}, {}, {}
    seen = set()
    scales = set()
    for section, layout in _headers(block, year):
        for field, lines, pages, label in _rows(section):
            if layout.year_end and field not in ("assets_total", "parent_equity"):
                if field in ("weighted_roe", "basic_eps"):
                    continue
                raise ReportError("flow_in_year_end_columns")
            if field in seen:
                raise ReportError("duplicate_" + field)
            seen.add(field)
            try:
                scale = _scale(field, label, table_unit)
                if field not in ("basic_eps", "weighted_roe"):
                    scales.add(scale)
                current, previous, older = _values(
                    field, lines, layout, len(pages) > 1, scale,
                )
                if scale:
                    with localcontext() as context:
                        context.prec = 48
                        current, previous, older = (
                            _yuan(x, scale) if x is not None else None
                            for x in (current, previous, older)
                        )
            except ReportError as exc:
                if field in _REQUIRED or exc.reason in ("inconsistent_change", "conflicting_unit"):
                    raise ReportError(field + "_" + exc.reason) from None
                continue
            values[field] = current
            pagenos[field] = pages
            for offset, amount in ((1, previous), (2, older)):
                if amount is not None and not restated and not label.endswith("[注]"):
                    prior.setdefault(year - offset, {})[field] = amount
    if len(scales) > 1:
        raise ReportError("unverified_unit")
    for field in _REQUIRED:
        if field not in values:
            raise ReportError("missing_" + field)
    return Report(symbol=symbol, year=year, pagenos=pagenos, prior=prior, **values)


def _yuan(value, scale):
    amount = value * 10**scale
    if amount.as_tuple().exponent >= -2:
        return amount
    fixed = amount.quantize(Decimal("0.01"))
    if fixed != amount:
        raise ReportError("invalid_precision")
    return fixed
