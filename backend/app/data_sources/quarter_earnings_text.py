"""Q1/Q3 earnings in a single Chinese issuer report.

The caller must authenticate the exchange attachment, edition and release clock.
No prior amount is recovered from a rate, another filing or a cumulative column.
"""

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, localcontext
from hashlib import sha256
from unicodedata import normalize

from app.data_sources import annual_report_text as annual
from app.data_sources.annual_report_text import ReportError


@dataclass(frozen=True, slots=True)
class Line:
    page: int
    line: int
    text: str

    @property
    def compact(self):
        return annual._compact(normalize("NFKC", self.text))


@dataclass(frozen=True, slots=True)
class Metric:
    current: Decimal | None
    prior: Decimal | None
    prior_before: Decimal | None
    change_pct: Decimal | None
    change_text: str | None
    comparable: bool
    issues: tuple[str, ...]
    evidence: tuple[Line, ...]


@dataclass(frozen=True, slots=True)
class Period:
    parent_holder_net_profit: Metric
    adjusted_parent_profit: Metric


@dataclass(frozen=True, slots=True)
class Report:
    symbol: str
    year: int
    quarter: int
    issuer: str
    pdf_sha256: str
    unit: str
    currency: str
    restated: bool
    comparable: bool
    single: Period
    ytd: Period
    pagenos: tuple[int, ...]
    issues: tuple[str, ...]
    header: tuple[Line, ...]
    restatement_notes: tuple[Line, ...]

    @property
    def parent_holder_net_profit(self):
        return self.single.parent_holder_net_profit.current

    @property
    def prior_parent_holder_net_profit(self):
        return self.single.parent_holder_net_profit.prior

    @property
    def adjusted_parent_profit(self):
        return self.single.adjusted_parent_profit.current

    @property
    def prior_adjusted_parent_profit(self):
        return self.single.adjusted_parent_profit.prior


_PARENT = "parent_holder_net_profit"
_ADJUSTED = "adjusted_parent_profit"
_SCALE = {"元": 0, "千元": 3, "万元": 4, "百万元": 6}
_EMPTY = frozenset(("-", "--", "—", "——", "/", "不适用"))
_TITLE = re.compile(r"(?<![0-9])([0-9]{4})年?第([一二三四1234])季度报告")
_ISSUER = re.compile(r"^(?:[0-9]{6})?([\u4e00-\u9fffA-Za-z()]{2,42}?股份有限公司)")
_CODES = re.compile(r"(?:公司|股票|证券)代码(?:\(A股\)|\(A/H\)|A股)?:?([0-9]{6})(?![0-9])")
_INVALID_EDITION = (
    r"更正|修订|补充|修正|修改|更新|撤销|撤回|取消|作废|勘误|重述|调整版|重新披露|"
    r"摘要|正文|解读|英文|英语|翻译|提示性"
)
_BAD_COVER = re.compile(
    _INVALID_EDITION + r"|业绩快报|季度报告公告|年度报告|代为披露|关于.{0,55}季度报告"
)
_CAPTION = re.compile(r"主要会计数据(?:和|及|与)财务指标")
_BOUND = re.compile(
    r"^(?:本报告期末|报告期末|年末|总资产|资产总额|归属于上市公司股东的净资产|"
    r"经营活动产生的现金流|基本每股收益|稀释每股收益|加权平均净资产收益率|"
    r"(?:\([一二三四]\))?非经常性损益项目|合并资产负债表|合并利润表)"
)
_FOREIGN = re.compile(r"美元|港元|港币|外币|欧元|日元|USD|HKD|人民币以外", re.I)
_WRONG_SCOPE = re.compile(
    r"母公司(?:财务|单独|报表|口径)|本行口径|单体|个别报表|分公司|其中子公司|"
    r"本公司(?:本部|口径)|分部业绩|非合并|不含子公司|普通股股东|优先股股息|"
    r"仅含|仅包括|仅限|持续经营(?:业务|净利润)|终止经营(?:业务|净利润)|剔除|模拟合并|合并范围之外"
)
_UNIT = re.compile(r"^\(?(?:金额)?单位:?(?:人民币)?(百万元|万元|千元|元)(?:[,;]?币种:人民币)?\)?$")
_LABELS = {
    name: kind for name, kind in annual._LABELS.items()
    if kind in (_PARENT, _ADJUSTED) and "(" not in name
}
_LABELS.update({
    "归属于母公司股东的扣除非经常性损益后的净利润": _ADJUSTED,
    "扣除非经常性损益后归属于母公司股东的净利润": _ADJUSTED,
})
_MARK = re.compile(r"^(?:归属于|扣除非经常性损益)")
_FIRST_ROW = re.compile(r"^(?:营业总?收入|归属于|扣除非经常性损益|利息净收入)")
_NEGATIVE = str.maketrans("−﹣－", "---")


def _check(test, reason):
    if not test:
        raise ReportError(reason)


def _lines(text):
    for page, body in enumerate(text.split("\f"), 1):
        for line, value in enumerate(body.splitlines(), 1):
            if value.strip():
                yield Line(page, line, value.rstrip())


def _intro(lines, symbol, year, quarter):
    first = [r for r in lines if r.page <= 3][:180]
    intro = "".join(r.compact for r in first)
    cover = re.split(r"重要(?:内容)?提示|本公司(?:及|董事会)|一、主要财务数据", intro)[0][:1400]
    _check(not _BAD_COVER.search(cover) and not re.search(
        r"本(?:文件|报告|公告)(?:系|为|是)(?:对原报告的)?(?:更正|修订|修正|补充)", intro,
    ), "not_original_quarter")
    expected = str(year), str(quarter)
    digits = str.maketrans("一二三四", "1234")
    titles = {(y, q.translate(digits)) for y, q in _TITLE.findall(cover)}
    _check(titles == {expected}, "wrong_quarter")
    _check(set(_CODES.findall(cover)) == {symbol[:6]}, "wrong_issuer")
    issuers = {m[1] for line in first if (m := _ISSUER.match(line.compact)) and m[1] in cover}
    _check(len(issuers) == 1, "unverified_issuer")
    issuer = issuers.pop()
    # Repeated titles must still name this issuer and this quarter, including
    # a revision marker or a wrapped title appearing on the following line.
    for i, r in enumerate(lines):
        if r.line > 10:
            continue
        if match := _CODES.match(r.compact):
            _check(match[1] == symbol[:6], "wrong_issuer")
        group = "".join(q.compact for q in lines[i:i + 3] if q.page == r.page)
        for m in _TITLE.finditer(group):
            if m.start() >= len(r.compact):
                continue
            after = group[m.end():].lstrip("([【:、")
            _check(
                (m[1], m[2].translate(digits)) == expected
                and not re.match(_INVALID_EDITION, after),
                "wrong_running_title",
            )
            prefix = group[:m.start()]
            if not prefix and i and lines[i - 1].page == r.page:
                prefix = lines[i - 1].compact
            other = _ISSUER.match(prefix)
            _check(not other or other[1] == issuer, "wrong_issuer")
    return issuer


@dataclass(frozen=True, slots=True)
class _Column:
    period: str
    kind: str
    percent: bool = False


def _headings(header, year, quarter):
    """Recognize controls by caption. A two-period layout never shares a numeric column."""
    end = 3 if quarter == 1 else 9
    start = end - 2
    months = rf"{start}[-至]{end}月"
    cumulative = r"年初(?:至|到)(?:本)?报告期末(?:\(1[-至]9月\))?"
    numeral = "一" if quarter == 1 else "三"
    current = (
        rf"(?:(?:本报告期|本季度)(?:\({months}\))?|{year}年{months}|{year}年第{numeral}季度)"
    )
    prior = rf"(?:上年同期|{year - 1}年{months})"
    growth = r"(?:比上年同期增减(?:变动幅度)?|同比增减|较上年同期增减)(?:\(%\)|%)?"
    if quarter == 1:
        current = rf"(?:{current}|年初(?:至|到)报告期末(?:\(1[-至]3月\))?)"
    ytd = rf"(?:{cumulative}|{year}年1[-至]9月)"
    ytd_prior = rf"(?:上年同期|上年初(?:到|至)上年报告期末(?:\(1[-至]9月\))?|{year - 1}年1[-至]9月)"
    text = header.removeprefix("项目").replace("—", "-").replace("~", "-")
    cols = []
    for scope, label, prev in (("single", current, prior), ("ytd", ytd, ytd_prior)):
        if scope == "ytd" and quarter == 1:
            break
        m = re.match(label, text)
        if not m:
            continue
        text = text[m.end():]
        cols.append(_Column(scope, "current"))
        if m := re.match(prev, text):
            text = text[m.end():]
            if m := re.match(r"(?:\(调整前\)|调整前)(?:\(调整后\)|调整后)", text):
                cols.append(_Column(scope, "before"))
                text = text[m.end():]
            cols.append(_Column(scope, "prior"))
        if m := re.match(rf"(?:{label})?{growth}", text):
            cols.append(_Column(scope, "change", "%" in m[0]))
            text = text[m.end():]
        if cols[-1].kind == "current":
            return None
    if text or not cols:
        return None
    if quarter == 3 and {c.period for c in cols} == {"single"} and not re.search(
        rf"{year}年(?:{months}|第三季度)|(?:本报告期|本季度)\({months}\)", header,
    ):
        return None
    return tuple(cols)


def _stacked_headings(titles, year, quarter):
    # Explicit layout whitespace binds stacked words to the same column.
    # Reject a crossed column, a tie, or any reconstruction changing the cell count.
    groups = []
    for row in titles:
        fragments = []
        for hit in re.finditer(r"\S(?:.*?\S)?(?=  |$)", row.text):
            word = annual._compact(normalize("NFKC", hit[0]))
            if word == "项目":
                continue
            fragments.append((hit.start() + hit.end(), word))
        if fragments:
            groups.append(fragments)
    if not 2 <= len(groups) <= 5:
        return None
    base = max(groups, key=len)
    if not 2 <= len(base) <= 8:
        return None
    anchors = [x for x, _ in base]
    labels = [""] * len(anchors)
    for line in groups:
        last = -1
        for x, word in line:
            distances = [abs(x - anchor) for anchor in anchors]
            i = distances.index(min(distances))
            if i <= last or distances.count(distances[i]) != 1:
                return None
            labels[i] += word
            last = i
    columns = _headings("".join(labels), year, quarter)
    if columns and len(columns) == len(labels):
        return columns
    return None


def _header(rows, year, quarter):
    units, titles = set(), []
    for row in rows:
        s = row.compact
        if unit := _UNIT.fullmatch(s):
            units.add(unit[1])
        elif s == "币种:人民币" or re.match(
            r"^(?:公司是否|本公司是否|是否需|[□√☑✓\uf052]|是[□√☑✓\uf052])", s,
        ):
            continue
        else:
            titles.append(row)
    _check(len(units) <= 1, "conflicting_unit")
    columns = _headings("".join(r.compact for r in titles), year, quarter)
    if not columns:
        columns = _stacked_headings(titles, year, quarter)
    _check(columns is not None, "unverified_columns")
    return columns, next(iter(units), None)


def _period_notes(text, year, quarter):
    # "本报告期" under a quarterly heading still loses to an explicit contrary footnote.
    text = text.replace("—", "-").replace("~", "-")
    for hit in re.finditer(
        r"(年初[至到]本?报告期末|本报告期)(?:是指|指|为|系|:)([^;。,\n]{1,64})", text,
    ):
        note = hit[2]
        if not re.search(r"[0-9]月|第[一二三四]季度|本年度初|年初[至到]", note):
            continue
        end = 3 if quarter == 1 else 9
        start = 1 if hit[1] != "本报告期" else end - 2
        last_day = 31 if end == 3 else 30
        _check(
            bool(re.match(
                rf"^(?:自)?(?:{year}年)?(?:0?{start}[-至]0?{end}月|"
                rf"0?{start}月(?:0?1日)?(?:起)?[-至到](?:{year}年)?0?{end}月{last_day}日)",
                note,
            )) or (
                hit[1] == "本报告期"
                and re.match(rf"^(?:{year}年)?第{'一' if quarter == 1 else '三'}季度", note)
            ),
            "contradictory_period_note",
        )


def _period_metric(values, lines, columns, scope, field, scale, restated):
    if not values:
        return Metric(None, None, None, None, None, False, ("missing_row",), ())
    cells = {
        c.kind: (v, c) for c, v in zip(columns, values, strict=True) if c.period == scope
    }
    if not cells:
        return Metric(None, None, None, None, None, False, ("missing_period",), ())

    def amount(key):
        if key not in cells:
            return None
        token = _token(cells[key][0])
        if token in _EMPTY:
            return None
        value = annual._number(token, field, scale)
        return annual._yuan(value, scale)

    current, prior, original = (amount(k) for k in ("current", "prior", "before"))
    issues = []
    if current is None:
        issues.append("missing_amount")
    if prior is None:
        issues.append("no_printed_prior")
    if restated:
        issues.append("restated")
    change, rate = None, None
    if "change" in cells:
        change, col = cells["change"]
        token = _token(change)
        if token not in _EMPTY:
            _check(col.percent or token.endswith(("%", "%)")), "unverified_growth_unit")
            rate = annual._number(token, "weighted_roe")
            if current is not None and prior is not None:
                _check(prior != 0, "zero_base_change")
                expected = (current - prior) * 100 / abs(prior)
                unit = Decimal(1).scaleb(rate.as_tuple().exponent)
                _check(expected.quantize(unit, rounding=ROUND_HALF_UP) == rate, "growth_mismatch")
    return Metric(current, prior, original, rate, change, not issues, tuple(issues), tuple(lines))


def _token(value):
    return normalize("NFKC", value).translate(_NEGATIVE)


def _row(lines, pos, width):
    start = pos
    cells, label = [], ""
    unit = None
    while pos < len(lines) and pos < start + 6:
        row = lines[pos]
        printed = row.text.split()
        tokens = [_token(v) for v in printed]
        first = next((
            i for i, t in enumerate(tokens) if t in _EMPTY or re.match(r"^\(?[+0-9-]", t)
        ), len(tokens))
        label += "".join(tokens[:first])
        if tokens[first:]:
            _check(not cells, "ambiguous_cell_wrap")
            cells = printed[first:]
            _check(len(cells) == width, "wrong_cell_count")
        pos += 1
        if unit_hit := re.search(r"\((?:人民币)?(百万元|万元|千元|元)\)$", label):
            unit, label = unit_hit[1], label[:unit_hit.start()]
        if label in _LABELS and cells:
            if pos < len(lines) and re.fullmatch(
                r"\((?:人民币)?(?:百万元|万元|千元|元)\)", lines[pos].compact,
            ):
                _check(not unit, "duplicate_unit")
                unit = lines[pos].compact[1:-1].removeprefix("人民币")
                pos += 1
            if pos < len(lines) and re.match(
                r"^\(?(?:不含|扣除(?!非经常性损益后归属)|扣非|剔除|普通股|优先股)",
                lines[pos].compact,
            ):
                raise ReportError("ambiguous_profit_qualifier")
            _check(lines[start].page == lines[pos - 1].page, "cross_page_amount")
            return pos, _LABELS[label], unit, cells
        _check(any(k.startswith(label) for k in _LABELS), "unverified_profit_label")
    raise ReportError("incomplete_profit_row")


def _table(lines, year, quarter):
    captions = [
        i for i, r in enumerate(lines) if r.page <= 6 and _CAPTION.search(r.compact)
    ]
    _check(len(captions) == 1, "missing_or_ambiguous_table")
    start = captions[0]
    top = next((
        i for i in range(start + 1, min(start + 24, len(lines)))
        if _FIRST_ROW.match(lines[i].compact)
    ), None)
    _check(top is not None, "missing_table_body")
    header = lines[start:top]
    end = next((
        i for i in range(top + 1, min(top + 45, len(lines))) if _BOUND.match(lines[i].compact)
    ), None)
    _check(end is not None, "missing_table_boundary")
    context = "".join(r.compact for r in lines[max(0, start - 1):end])
    _check(not _FOREIGN.search(context), "wrong_currency")
    if _WRONG_SCOPE.search(context) or annual._OTHER_BASIS.search(context):
        raise ReportError("unverified_scope")
    notes = "".join(r.compact for r in lines[start:end + 20])
    _period_notes(notes, year, quarter)
    _check(not re.search(
        r"(?:上述指标|归属于上市公司股东的净利润|扣非净利润)(?:均)?(?:指|仅|为|采用)"
        r"[^;。]{0,22}(?:母公司口径|本行口径|普通股股东|子公司口径)", notes,
    ), "unverified_scope")
    columns, heading_unit = _header(header[1:], year, quarter)
    restated = any(c.kind == "before" for c in columns) or annual._restatement_note(notes)
    restatement_notes = ()
    if restated:
        restatement_notes = tuple(
            r for r in lines[start:end + 20]
            if re.search(r"追溯|调整[前后]|重述|重新表述", r.compact)
        )
    units = {heading_unit} if heading_unit else set()
    table = {}
    i = top
    while i < end:
        if not _MARK.match(lines[i].compact):
            i += 1
            continue
        stop, field, unit, values = _row(lines[:end], i, len(columns))
        _check(field not in table, "duplicate_metric")
        _check(unit or heading_unit, "unverified_unit")
        if unit:
            units.add(unit)
        table[field] = values, lines[i:stop]
        i = stop
    _check(_PARENT in table, "no_parent_profit")
    _check(len(units) == 1, "conflicting_unit")
    unit = units.pop()

    def period(scope):
        return Period(*(
            _period_metric(
                *table.get(field, ((), ())), columns, scope, field, _SCALE[unit], restated,
            )
            for field in (_PARENT, _ADJUSTED)
        ))

    return unit, restated, period("single"), period("ytd"), tuple(header), restatement_notes


def parse(body: bytes, symbol: str, year: int, quarter: int) -> Report:
    """Return printed consolidated amounts in CNY and percent changes in percentage units."""
    _check(
        type(symbol) is str and re.fullmatch(r"(?:6[0-9]{5}\.SH|[03][0-9]{5}\.SZ)", symbol)
        and type(year) is int and 2020 <= year <= 2026
        and type(quarter) is int and quarter in (1, 3),
        "invalid_scope",
    )
    lines = tuple(_lines(annual.extract(body)))
    issuer = _intro(lines, symbol, year, quarter)
    with localcontext() as ctx:
        ctx.prec = 80
        unit, restated, single, ytd, header, restatement_notes = _table(lines, year, quarter)
    issues, evidence = [], [*header, *restatement_notes]
    for name, period in (("single", single), ("ytd", ytd)):
        for key in (_PARENT, _ADJUSTED):
            metric = getattr(period, key)
            evidence.extend(metric.evidence)
            if quarter != 1 or name == "single":
                issues.extend(f"{name}.{key}.{i}" for i in metric.issues)
    return Report(
        symbol, year, quarter, issuer, sha256(body).hexdigest(), unit, "CNY", restated,
        single.parent_holder_net_profit.comparable and single.adjusted_parent_profit.comparable,
        single, ytd, tuple(sorted({line.page for line in evidence})), tuple(issues), header,
        restatement_notes,
    )
