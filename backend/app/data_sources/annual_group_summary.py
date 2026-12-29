"""Read four annual CNY amounts from the reviewed mainland A-share summary layouts.

The caller authenticates the original disclosure. All column and scope evidence
must come from this document, including the two optional comparison years.
"""

import re
from datetime import date
from decimal import ROUND_HALF_UP, Context, Decimal, localcontext
from typing import NamedTuple
from unicodedata import normalize

from app.data_sources import annual_report_text as annual
from app.data_sources.annual_report_text import Report, ReportError

_SCOPE = {
    "601088.SH": (2020, "中国神华能源股份有限公司"),
    "600332.SH": (2022, "广州白云山医药集团股份有限公司"),
    "600938.SH": (2023, "中国海洋石油有限公司"),
    "000063.SZ": (2023, "中兴通讯股份有限公司"),
    "601857.SH": (2020, "中国石油天然气股份有限公司"),
    "600028.SH": (2020, "中国石油化工股份有限公司"),
}
_FIELDS = ("revenue", "parent_holder_net_profit", "adjusted_parent_profit", "act_cash_flow_net")
_REVISED = re.compile(
    r"本(?:次披露的?)?(?:文件|公告|摘要|报告|年报|年度报告)(?:摘要)?(?:系|为|是)"
    r"(?:对原报告的)?(?:更正|修订|修正|补充|勘误|更新)"
)
_SEPARATE = (
    r"(?:单体|个别|单独|非合并)(?:口径|(?:会计|财务)?(?:数据|指标|报表|报告))"
    r"|母公司(?:单体|个别|单独)"
)
_TABLE_SCOPE = re.compile(rf"(?:本表|上表|下表|以下数据|上述数据)[^。;]{{0,24}}(?:{_SEPARATE})")
_YEAR = r"(?:(?:19|20)[0-9]{2}|[一二][〇零一二三四五六七八九]{3})"
_PRIOR_DATA = (
    rf"(?:以前|以往|之前|历|上|前[一二两三]|(?:{_YEAR}(?:年度?)?[和及与、,]){{0,4}}{_YEAR})"
    r"年(?:度)?末?的?(?:合并)?(?:会计数据|会计报表|财务报表|财务报告|财务数据|比较数据)"
)
_RESTATEMENT = r"(?:追溯调整|追溯重述|重新表述|重述)"
_RESTATED = re.compile(
    rf"{_PRIOR_DATA}(?:均?已(?:经)?)?(?:进行(?:了)?|作(?:出|了)?|予以|经)?{_RESTATEMENT}|"
    rf"(?:(?:已(?:经)?|进行了|予以){_RESTATEMENT}了?|{_RESTATEMENT}了){_PRIOR_DATA}"
)


class _Columns(NamedTuple):
    count: int
    change: int
    digits: int
    scale: int = 6


def _require(condition, reason):
    if not condition:
        raise ReportError(reason)


def supports(symbol: str, year: int) -> bool:
    """Route every reviewed issuer-year here, including documented scope gaps."""
    return (
        type(symbol) is str and symbol in _SCOPE and type(year) is int
        and _SCOPE[symbol][0] <= year <= 2025
    )


def _pages(text, symbol, year):
    _require(supports(symbol, year), "invalid_scope")
    _require(type(text) is str and len(text) <= annual.MAX_TEXT and text.strip(), "invalid_text")
    try:
        _require(len(text.encode("utf-8")) <= annual.MAX_TEXT, "text_limit")
    except UnicodeError:
        raise ReportError("invalid_text") from None
    pages = normalize("NFKC", text).replace("−", "-").rstrip("\f").split("\f")
    _require(len(pages) <= annual.MAX_PAGES, "page_limit")
    return pages


def _amount(token, scale):
    """Convert the printed unit to yuan without rounding a fractional cent."""
    value = annual._number(token, "revenue", scale)
    with localcontext(Context(prec=48)):
        return annual._yuan(value, scale)


def _change(token, current, previous):
    if token.startswith("(") and token.endswith("%)"):
        token = token[:-2] + ")"
    printed = annual._number(token.removesuffix("%"), "revenue", 2)
    _require(previous != 0, "invalid_comparison")
    with localcontext(Context(prec=48)):
        residual = printed * abs(previous) - (current - previous) * 100
        half_unit = Decimal("0.5").scaleb(printed.as_tuple().exponent)
        _require(abs(residual) <= half_unit * abs(previous), "inconsistent_change")


def _result(symbol, year, rows, comparable):
    _require(set(rows) == set(_FIELDS), "incomplete_group_amounts")
    amounts = {key: cells[0] for key, (cells, _) in rows.items()}
    pages = {key: source_pages for key, (_, source_pages) in rows.items()}
    prior = {}
    if comparable:
        for offset in (1, 2):
            prior[year - offset] = {key: cells[offset] for key, (cells, _) in rows.items()}
    return Report(symbol=symbol, year=year, pagenos=pages, prior=prior, **amounts)


def _single(lines, caption):
    indices = [i for i, row in enumerate(lines) if row.compact == caption]
    _require(len(indices) == 1, "ambiguous_table")
    return indices[0]


def _compact(lines):
    return "".join(row.compact for row in lines)


def _chinese_year(year):
    return str(year).translate(str.maketrans("0123456789", "零一二三四五六七八九"))


def _cover(pages, symbol, year, announced):
    name = _SCOPE[symbol][1]
    cover = annual._compact(pages[0]).partition("重要提示")[0]
    _require(name in cover and not annual._REVISION.search(cover), "wrong_issuer")
    if symbol == "601857.SH":
        expected = (
            name + "PETROCHINACOMPANYLIMITED(于中华人民共和国注册成立之股份有限公司)"
            "(于香港联交所股票代码:857;于上海证券交易所股票代码:601857)"
            + _chinese_year(year) + "年度业绩公告(年度报告摘要)1"
        )
        _require(cover == expected, "wrong_report")
    elif symbol == "600028.SH":
        heading = name + ("ChinaPetroleum&ChemicalCorporation" if year < 2025 else "")
        title = "年年度报告摘要" if year < 2025 else "年度报告摘要"
        expected = re.escape(f"{heading}{year}{title}(截至{year}年12月31日止)")
        match = re.fullmatch(expected + rf"{year+1}年3月([12][0-9])日中国北京1", cover)
        _require(match, "wrong_report")
        if announced is not None:
            _require(date(year + 1, 3, int(match[1])) <= announced, "later_cover_date")
    elif symbol == "600332.SH":
        expected = f"公司代码:600332公司简称:白云山{name}{year}年年度报告摘要一、"
        _require(cover == expected, "wrong_report")
    elif symbol == "601088.SH" and year == 2020:
        _require(cover == f"{name}2020年度报告摘要第一节", "wrong_report")
        _require(
            "股票简称中国神华中国神华股票代码60108801088上市交易所上海证券交易所"
            in annual._compact(pages[0]),
            "wrong_issuer",
        )
    elif symbol == "601088.SH":
        title = "年年度报告摘要" if year == 2021 else "年度报告摘要"
        expected = f"公司代码:601088公司简称:中国神华{name}{year}{title}1"
        _require(cover == expected, "wrong_report")
    elif symbol == "000063.SZ":
        digits = _chinese_year(year).replace("零", "〇")
        _require(re.fullmatch(
            rf"证券代码\(A/H\):000063/(?:00)?763证券简称\(A/H\):中兴通讯公告编号:"
            rf"{year+1}[0-9]{{2}}{name}{digits}年年度报告摘要1、", cover,
        ), "wrong_report")
    elif symbol == "600938.SH":
        title = f"公司代码:600938公司简称:中国海油{name}{year}年年度报告摘要"
        _require(cover == title + ("-1-" if year > 2023 else ""), "wrong_report")


class _Table:
    """Read contiguous rows in their printed order, with no search for missing cells."""

    def __init__(self, lines, caption):
        self.lines = lines
        self.i = _single(lines, caption) + 1
        self.page = lines[self.i - 1].page
        # Reject a qualifying caption directly above the selected section.
        # Other sections can legitimately contain standalone or IFRS amounts.
        lead = _compact(lines[max(0, self.i - 5):self.i - 1])
        _require(
            not annual._OTHER_BASIS.search(lead) and not re.search(_SEPARATE, lead),
            "unverified_scope",
        )

    def _next(self):
        _require(self.i < len(self.lines), "incomplete_group_table")
        row = self.lines[self.i]
        _require(row.page == self.page and len(row.text) <= 2000, "unexpected_layout")
        self.i += 1
        return row

    def expect(self, *headers):
        for header in headers:
            _require(self._next().compact == header, "unverified_columns")

    def read(self, expected, count, *, split_change=False):
        label, parts = "", []
        for _ in range(5):
            row = self._next()
            fragment, cells = annual._parts(row)
            label += fragment
            _require(expected.startswith(label), "unexpected_group_label")
            if cells:
                parts.append(cells)
            if label == expected and parts:
                break
        _require(label == expected and parts, "incomplete_group_row")
        if split_change:
            # Guangzhou FY25 prints the YoY amount over the middle column.
            _require([len(p) for p in parts] == [1, 5], "ambiguous_cells")
            cells = annual._cells(parts, count)
            _require(cells[2] == parts[0][0][1], "misplaced_change")
            return cells
        _require(len(parts) == 1 and len(parts[0]) == count, "ambiguous_cells")
        return [value for _, value in parts[0]]


def _money(token, scale):
    value = _amount(token, scale)
    decimals = 2 if scale == 0 else 0
    _require(value.as_tuple().exponent == -decimals, "unexpected_precision")
    return value


def _annual(table, layout, labels, *, mixed=False, percent=False, dash=False, split=False):
    rows = {}
    for field, label in labels:
        cells = table.read(label, layout.count, split_change=split and field == 3)
        change = cells.pop(layout.change)
        amounts = tuple(_money(value, layout.scale) for value in cells)
        if field is None:
            continue
        current, previous = amounts[:2]
        if mixed and field in (1, 2):
            # PetroChina FY21 used amount changes for both profit rows.
            _require(_money(change, layout.scale) == current - previous, "inconsistent_change")
        elif dash and field == 2:
            _require(change == "-" and previous < 0 < current, "inconsistent_change")
        else:
            number = rf"[0-9]+\.[0-9]{{{layout.digits}}}" + ("%" if percent else "")
            _require(
                re.fullmatch(rf"{number}|\({number}\)", change),
                "invalid_change_precision",
            )
            _change(change, current, previous)
        rows[_FIELDS[field]] = (amounts, (table.page,))
    return rows


_CASH = "经营活动产生的现金流量净额"
_PARENT = "归属于母公司股东的"
_COMPANY = "归属于本公司股东的"
_ADJUSTED = "扣除非经常性损益"


def _baiyun(lines, year):
    """Bind the five-year table to the audited, exact group profit in the cover notes."""
    heading = {2022: "集团", 2025: ""}.get(year, "本报告期末")
    table = _Table(lines, f"四、{heading}主要会计数据和财务指标")
    prefix = _compact(row for row in lines[:table.i] if row.page == 1)
    statement = (
        f"1.4本集团与本公司截至{year}年12月31日止年度之财务报告乃按中国企业会计准则编制"
    )
    _require(statement in prefix, "unverified_basis")
    verification = re.findall(
        rf"审计确认:{year}年度本集团实现归属于本公司股东的合并净利润为?人民币([0-9,.]+)元",
        prefix,
    )
    _require(len(verification) == 1, "unverified_consolidation")
    _require(_single(lines, "4.1主要会计数据") == table.i, "ambiguous_table")
    yuan = year == 2025
    rest = f"{year-2}年{year-3}年{year-4}年"
    extra, change = ("增", "减(%)") if yuan else ("", "增减(%)")
    table.expect(
        "4.1主要会计数据", f"主要会计数据{year}年{year-1}年本年比上年{extra}{rest}", change,
    )
    labels = [
        (0, "营业收入"), (1, _COMPANY + "净利润"),
        (2, _COMPANY + _ADJUSTED + "的净利润"), (3, _CASH),
    ]
    labels.insert(1 if yuan else 4, (None, "利润总额"))
    unit = "(人民币元)" if yuan else "(人民币千元)"
    scale = 0 if yuan else 3
    rows = _annual(
        table, _Columns(6, 2, 2, scale), [(k, label + unit) for k, label in labels], split=yuan,
    )
    table.expect(
        f"主要会计数据{year}年末{year-1}年末本年比上年{extra}" + rest.replace("年", "年末"),
        change,
    )
    profit = _money(verification[0], 0)
    rounded = profit.quantize(Decimal("0.01") if yuan else Decimal("1E3"), ROUND_HALF_UP)
    _require(rounded == rows[_FIELDS[1]][0][0], "inconsistent_consolidation")
    return rows, True


def _petrochina(lines, year):
    """Section 2.1 is international. Only 2.2 has the required Chinese scope."""
    standard = "国际财务报告" + ("会计" if year >= 2023 else "") + "准则"
    international = _single(lines, f"2.1按{standard}编制的主要财务数据")
    table = _Table(lines, "2.2按中国企业会计准则编制的主要财务数据")
    basis = f"本集团按中国企业会计准则及{standard}编制的{_chinese_year(year)}年度财务报告"
    _require(
        international < table.i - 1 and basis in _compact(lines[:international])
        and lines[table.i - 2].compact.startswith("归属于母公司股东权益"),
        "unverified_basis",
    )
    table.expect("单位:人民币百万元")
    adjusted = year in (2023, 2024)
    if adjusted:
        pair = "(追溯后)(a)(追溯前)"
        table.expect(
            f"{year-1}年{year-1}年本年比上年{year-2}年{year-2}年",
            f"项目{year}年{pair}增减(%){pair}",
        )
    elif year <= 2021:
        table.expect(
            f"项目{year}年{year-1}年本年比上年{year-2}年", "增减(%)" if year == 2020 else "增减",
        )
    else:
        unit = "(%)" if year == 2025 else ""
        table.expect("本年比上年", f"项目{year}年{year-1}年增减{unit}{year-2}年")
    net = "净(亏损)/利润" if year == 2020 else "净利润/(亏损)" if year <= 2022 else "净利润"
    labels = [
        (0, "营业收入"), (None, "营业利润"), (1, _PARENT + "净利润"),
        (2, _PARENT + _ADJUSTED + "的" + net), (3, _CASH),
    ]
    layout = _Columns(6, 3, 1) if adjusted else _Columns(4, 2, 1)
    rows = _annual(table, layout, labels, mixed=year == 2021, percent=year in (2021, 2022))
    _require(table._next().compact.startswith("加权平均净资产收益率(%)"), "missing_table_end")
    return rows, not adjusted


def _sinopec(lines, year):
    label = "3.1" if year == 2020 else "(1)"
    table = _Table(lines, f"{label}按中国企业会计准则编制的{year}年本公司主要财务数据")
    title = ("3" if year == 2020 else "2.3") + "会计数据和财务指标摘要"
    _require(lines[table.i - 2].compact == title, "unverified_basis")
    prefix = _compact(lines[:table.i])
    profile = (
        "股票简称中国石化中国石油化工股份SINOPECCORP.SINOPECCORP."
        "股票代码60002800386SNPSNP股票上市上海证券交易所香港联合交易所"
        if year <= 2021 else
        "股票简称中国石化中国石油化工股份股票代码60002800386股票上市证券交易所"
        "上海证券交易所香港联合交易所"
    )
    _require(profile in prefix and prefix.count("股票代码") == 1, "wrong_issuer")
    adjusted = year <= 2021
    table.expect("截至12月31日止年度")
    unit = "人民币百万元"
    if adjusted:
        def pair(y):
            return f"{y}年调整后{y}年调整前"

        table.expect(
            f"项目{year}年{pair(year-1)}本年比上{pair(year-2)}", "年增减",
            unit * 3 + "(%)" + unit * 2,
        )
    else:
        table.expect(f"项目{year}年{year-1}年本年比上年增减{year-2}年", unit * 2 + "(%)" + unit)
    adjusted_profit = _PARENT + _ADJUSTED + "后的净利润"
    labels = [
        (0, "营业收入"), (1, _PARENT + "净利润"),
        (2, adjusted_profit + ("/(亏损)" if year in (2021, 2022) else "")), (3, _CASH),
    ]
    if year == 2020:
        labels.insert(1, (None, "扣除与主营业务无关的营业收入"))
    layout = _Columns(6, 3, 1) if adjusted else _Columns(4, 2, 2 if year == 2022 else 1)
    rows = _annual(table, layout, labels, dash=year == 2021)
    # The loss-to-profit transition in FY21 has a dash for the adjusted YoY.
    # Require all four quarter sums AND each separately printed annual total.
    table.expect(
        f"{year}年分季度的主要财务指标", f"{year}年", "项目人民币百万元",
        "一季度二季度三季度四季度全年",
    )
    cash = _CASH.replace("活动", "活动(使用)/") if year in (2022, 2023, 2024) else _CASH
    for field, name in zip(
        _FIELDS, ("营业收入", _PARENT + "净利润", adjusted_profit, cash), strict=True,
    ):
        *quarters, total = [_money(token, 6) for token in table.read(name, 5)]
        _require(sum(quarters) == total == rows[field][0][0], "inconsistent_quarters")
    return rows, not adjusted


def _shenhua(lines, year):
    table = _Table(lines, "3.1近三年主要会计数据")
    _require(
        lines[table.i - 2].compact == "3.公司主要会计数据和财务指标"
        and f"本公司{year}年度按中国企业会计准则编制的财务报表" in _compact(lines[:table.i]),
        "unverified_basis",
    )
    unit = "单位:百万元币种:人民币"
    table.expect(unit, f"{year}年{year-1}年{year}年比{year-2}年")
    pair = "重述后重述前"
    if year in (2022, 2024):
        table.expect(f"{year-1}年增减", pair + "(%)" if year == 2022 else "(%)" + pair)
        layout = _Columns(5, 3 if year == 2022 else 2, 1)
    else:
        table.expect(f"{year-1}年增", pair + "减(%)" + pair)
        layout = _Columns(6, 3, 1)
    labels = [
        (0, "营业收入"), (None, "利润总额"), (1, _COMPANY + "净利润"),
        (2, _COMPANY + _ADJUSTED + "的净利润"), (3, _CASH),
    ]
    rows = _annual(table, layout, labels)
    ratio = "比" if year in (2022, 2024) else ""
    table.expect(f"{year}年末{year-1}年末{year}年末{ratio}{year-2}年末")
    # Same document, explicit Chinese-vs-international bridge. The first
    # financial columns are profits; the second set is year-end equity.
    bridge = _Table(lines, "3.3境内外会计准则下会计数据差异")
    _require(table.i <= bridge.i, "unverified_basis")
    bridge.expect(
        unit, _COMPANY + "净利润" + _COMPANY + "净资产",
        f"{year}年{year-1}年{year}年末{year-1}年末",
    )
    if layout.change == 3:
        bridge.expect(pair * 2)
    cells = bridge.read("按中国企业会计准则", layout.change * 2)
    profit = tuple(_money(v, 6) for v in cells[:layout.change])
    amounts, pages = rows[_FIELDS[1]]
    _require(profit == amounts[:layout.change], "inconsistent_consolidation")
    rows[_FIELDS[1]] = amounts, tuple(sorted({*pages, bridge.page}))
    # Each reviewed caption includes at least one restated comparative pair.
    return rows, False


def parse(text: str, symbol: str, year: int, *, announced: date | None = None) -> Report:
    """Accept only identified group statements with all four signed annual amounts."""
    pages = _pages(text, symbol, year)
    _cover(pages, symbol, year, announced)
    annual._check_running_titles(pages, symbol, year)
    lines = [
        annual._Line(number, line, annual._compact(line))
        for number, page in enumerate(pages, 1) for line in page.splitlines() if line.strip()
    ]
    body = _compact(lines)
    _require(not _REVISED.search(body), "revised_document")
    _require(not _TABLE_SCOPE.search(body), "unverified_scope")
    # A verified filing may still lack the required basis. Preserve these gaps
    # instead of trying a less restrictive parser or another provider.
    if symbol == "000063.SZ":
        caption = _single(lines, "3.3本集团近三年主要会计数据和财务指标")
        table = _compact(lines[caption:caption + 11])
        _require("归属于上市公司普通股股东的净利润" in table, "unverified_scope")
        raise ReportError("ordinary_shareholders_only")
    if symbol == "600938.SH":
        section = _single(lines, "主要财务数据")
        _require(
            "本公司分别按中国企业会计准则及国际/香港财务报告" in _compact(lines[:section]),
            "unverified_scope",
        )
        raise ReportError("unverified_accounting_basis")
    if symbol == "601088.SH" and year < 2022:
        _Table(lines, ("4.1" if year == 2020 else "3.1") + "近三年主要会计数据").expect(
            "单位:百万元",
        )
        raise ReportError("unverified_currency")
    reader = {
        "600332.SH": _baiyun, "601088.SH": _shenhua,
        "601857.SH": _petrochina, "600028.SH": _sinopec,
    }[symbol]
    with localcontext(Context(prec=48)):
        rows, comparable = reader(lines, year)
    # A subsequent correction is a different edition. A restatement in the
    # first edition only invalidates using that edition's comparative columns.
    if comparable and (annual._restatement_note(text) or _RESTATED.search(body)):
        comparable = False
    return _result(symbol, year, rows, comparable)
