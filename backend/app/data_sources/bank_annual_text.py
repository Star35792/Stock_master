"""Group-level bank ratios in one original annual summary, in percentage points.

An unmarked replacement cannot be identified from its text. Match the issuer
and original exchange notice before using a parsed observation in research.
"""

import re
from bisect import bisect_right
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, localcontext
from io import BytesIO
from typing import NamedTuple
from unicodedata import normalize

from pypdf import PdfReader

from app.data_sources.annual_report_text import MAX_BYTES, ReportError, _compact

MAX_PAGES = 120
MAX_TEXT = 3_000_000
_TITLE = re.compile(
    r"(?<![0-9])([0-9]{4})年(?:年度报告(?:摘要|\(摘要\)|_摘要)|度报告摘要|年报摘要)"
)
_YEAR_DIGITS = str.maketrans("〇零一二三四五六七八九", "00123456789")
_REVISION = re.compile("修订|更正|修正|更新版|调整版|补充|撤销|作废|勘误|重述版|取消")
_VERSION_MARK = re.compile(
    r"^[([【:、]?(?:20[0-9]{2}年(?:[0-9]{1,2}月(?:[0-9]{1,2}日)?)?)?"
    r"(?:修订|更正|修正|更新版|调整版|补充(?:版|稿|公告)|撤销|作废|勘误|重述版|取消)"
)
_ISSUER = re.compile(r"^(?:[0-9]{6})?([\u4e00-\u9fff]{1,24}银行股份有限公司)")
_CODE = re.compile(
    r"(?:公司|证券|股票)代码(?:\(A股\)|A股)?:?((?:[06][0-9]|30)[0-9]{4})(?![0-9])"
)
_PROFILE = re.compile(
    r"^(?:A股|(?:人民币)?普通股)(?:股票)?(?:上海|深圳)证券交易所.{1,18}?([036][0-9]{5})(?![0-9])"
)
_ORDINARY = re.compile(r"^普通股A股[^0-9]{2,24}([036][0-9]{5})(?![0-9])")
_DECLARATION = re.compile(
    r"(?:(?:本(?:年度)?报告(?:摘要)?|本年报)[^。;]{0,90}(?:数据|指标|资料)"
    r"|除(?:特别|另有)(?:说明|注明)外)[^。;]{0,180}"
)
_AFFIRMATIVE = re.compile(
    r"(?:除(?:特别|另有)(?:说明|注明)外,?"
    r"(?:20[0-9]{2}年度财务数据(?:及|和|与)指标)?"
    r"|^(?:本(?:年度)?报告(?:摘要)?|本年报)(?:所载|所列|中)?财务(?:数据(?:及|和|与)指标|资料))"
    r"(?:均?为|采用|按照|均?以)(?:本集团(?:口径|数据)|(?:本公司|本行|本集团|公司)?"
    r"(?:及(?:其|本行所属)?(?:控股|全资)?子公司"
    r"(?:[\u4e00-\u9fff]{1,40}有限(?:责任)?公司的)?)?"
    r"合并(?:口径|(?:财务)?(?:报表)?数据))(?=$|,|\))"
)
_LOCAL_GROUP = re.compile(
    r"^(?:本集团(?:口径|数据|资产质量指标|主要财务指标)?|集团口径|合并口径|集团合并"
    r"|(?:下表|以下)(?:数据|指标)均?为(?:本集团口径|合并口径))[:。]?$"
)
_GROUP_SECTION = re.compile(
    r"^(?:[0-9]+(?:\.[0-9]+)*\.?)?(?:报告期末,)?本集团"
    r"(?:按照中国会计准则编制的)?(?:主要会计数据和财务指标|补充财务比率)(?:如下:?)?$"
)
_SOLO = re.compile(
    r"母行|单体|母公司口径|未并表|非并表|非合并|未合并|非集团|仅资本|本行口径|银行口径"
    r"|本部口径|并表前口径|不包含?子公司|不含附属公司|银行本部|母公司数据|本行单独"
    r"|法人(?:口径|机构)"
    r"|(?:不|未|并非|并未|不是|并不)(?:采用|按照|使用|以|为|按|属于|根据|是)?"
    r"(?:本集团|本行|本公司|集团|公司)?(?:合并|集团|口径|并表)"
    r"|(?:均|按|以|为|采用|使用|系)(?:本行|母公司)(?:单独)?(?:数据|报表|财务数据|数值)"
    r"|境内(?:机构|分行|口径)|(?:本集团本行|本行本集团)"
)
_PARENT_STATEMENT = re.compile(
    r"^(?:[一二三四五六七八九十0-9.、()]+)?(?:母公司|本行)(?:单独)?"
    r"(?:财务报表|财务指标|资产负债表|利润表|资产质量指标)(?:\(%\)|\(续表?\))?:?$"
)
_LOAN_CLASS = (
    r"(?:个人|对公|公司|经营性|零售|企业|小微|房地产|信用卡|住房|消费|按揭|集团客户|外币|本币)"
    r"(?:类|经营性|经营|抵押|信用|住房)?(?:贷款|业务|客户(?:信贷)?)"
)
_SUBSET = re.compile(
    _LOAN_CLASS + r"(?:情况|资产质量|质量|风险)?(?:指标|比率)?(?:\(%\))?"
    r"(?:变动|变化|增减|分析)?[:)]?$"
)
_SUBSET_NOTE = re.compile(
    r"(?:(?:(?:上述|以上|下列|以下|本表|该表|前)(?:[两二2]项?)?(?:指标|数据|比率)?"
    r"|不良贷款(?:比)?率|拨备覆盖率|资产质量指标|贷款减值准备对不良贷款比率)"
    r"[^。;0-9]{0,22}?|\(|附?注:)"
    r"(?:(?:仅|只)(?:包括|包含|统计|涉及|指|含|限于?|为|反映)?|"
    r"(?:不|未)(?:含|包括|包含)|剔除|均为|采用|按)"
    r"(?:" + _LOAN_CLASS + r"|境[内外](?:分行|机构|业务))"
)
_NOT_SNAPSHOT = re.compile(
    r"年(?:初|中(?!国)|首|均)|期初|月均|日均|(?:全年|年内|年度|期内|报告期|期间)"
    r"(?:加权|算术)?平均|(?:加权|算术)平均(?!净资产收益率)"
)
# The printed change, amounts and footnotes can split the ROE label. A weighted
# average return elsewhere in this table does not date the NPL or coverage rows.
_WRAPPED_ROE = re.compile(
    r"扣除非经常性损益后的加权平均(?:[0-9,.()\-上升下降个百分点]+净资产收益率|"
    r"净[0-9,.()\-上升下降个百分点]+资产收益率|净资[0-9,.()\-上升下降个百分点]+产收益率|"
    r"净资产[0-9,.()\-上升下降个百分点]+收益率)"
)
_DEDUCTION = (
    r"(?:(?:扣除|扣减|减去|减除)(?:非经常性损益|优先股(?:股息|股利)|永续债利息|"
    r"其他权益工具(?:利息|股息|分配))|扣非)后的?"
)
_PROFIT_PREFIX = re.compile(_DEDUCTION + r"\)?$")
_PROFIT_SUFFIX = re.compile(r"^(?:附?注:?)?\(" + _DEDUCTION + r"\)")
_YEAR = re.compile(r"(?<![0-9])(20[0-9]{2})\s*年")
_BARE_YEARS = re.compile(
    r"^20[0-9]{2}\s+20[0-9]{2}\s+(?:本年)?比上年(?:变动|增长)?\s+20[0-9]{2}$"
)
_CHANGE = re.compile(
    r"本\s*(?:报告)?[年期]\s*末?\s*(?:比|同比)|同比|较上年|比上年|变化|增减|增\(减\)|增幅"
)
_LABEL = re.compile(
    r"(?:信用风险|拨备情况|资产质量|风险抵补)?"
    r"(?:(?P<npl>不良贷款(?:比)?率)"
    r"|(?P<coverage>(?:(?:不良)?贷款)?拨备覆盖率|贷款减值准备对不良贷款比率)"
    r"|(?P<profit>归属于(?:母公司|上市公司|本公司|本行|银行)(?:股东|所有者)的?净利润"
    r"|净利润\(归属于母公司股东\)))"
    r"(?P<unit>\(%\)|\((?:人民币)?(?:百万元|万元|千元|元)\))?(?:\((?:注)?[0-9]+\))?"
)
_BOUND = re.compile(r"^(?:[<>≥≤]=?\s*[0-9]+(?:\.[0-9]+)?%?|不适用|--?)(?:\(注\s*[0-9]+\))?\s+")
_NUMBER = re.compile(r"[+-]?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?")
_DIRECTION = {"上升": "+", "提高": "+", "增加": "+", "下降": "-", "减少": "-", "降低": "-"}
_POINTS = re.compile(
    r"(上升|提高|增加|下降|减少|降低)\s*([0-9]+(?:\.[0-9]+)?)\s*个百分点"
)
_GROUP_QUALITY = re.compile(
    r"报告期末,(?:按五级分类口径统计,)?本集团(?:实现不良贷款量率“双降”,)?"
    r"(?=(?:后三类)?不良贷款(?:余额|总额|率))[^。]{1,340}(?:。拨备覆盖率[^。]{1,72})?"
)
_STATED = re.compile(
    r"(不良贷款率|(?:不良贷款)?拨备覆盖率|不良贷款的准备金覆盖率)(?:为|达)?"
    r"([0-9]{1,5}(?:\.[0-9]{1,4})?)%,(?:与|较|比)上年末"
    r"(持平|(?:上升|提高|增加|下降|减少|降低)[0-9]{1,5}(?:\.[0-9]{1,4})?个百分点)"
)
_PARENT_NOTE = re.compile(
    r"本表中资本充足率、资产流动性比率、单一最大客户贷款比例、最大十家客户贷款比例、"
    r"拨备覆盖率、贷款拨备率按照上报监管机构数据计算,数据口径为母公司口径。"
)
_GROUP_PROFIT = re.compile(
    r"本集团(?P<subject>[^。]{0,115}?)归属于本行股东的净利润(?:为)?"
    r"(?P<profit>[0-9,.]{1,22})亿元,(?:同比|较上年|比上年)"
    r"(?P<direction>增长|增加|下降|减少)(?P<change>[0-9,.]{1,22})(?P<unit>%|亿元)"
)
_EXCLUDING_OCI = (
    "其中贷款减值准备余额(不含应计利息)不包括核算至其他综合收益项下的票据"
    "与福费廷的减值准备余额。"
)
_QUALITY_NOTES = (
    "8、不良贷款余额(不含应计利息)除以发放贷款和垫款总额(不含应计利息)。"
    "9、贷款减值准备余额(不含应计利息)除以不良贷款余额(不含应计利息)," + _EXCLUDING_OCI
    + "10、贷款减值准备余额(不含应计利息)除以发放贷款和垫款总额(不含应计利息),"
    + _EXCLUDING_OCI
)
_PERCENT = re.compile(
    r"(?:资产质量|风险抵补|监管|风险管理|补充财务|财务比率|主要财务)(?:类|指标|指标类)?\(%\)|单位:%"
)
_CNY = re.compile(r"(?:货币单位|币种)(?:为|以|均为|:)?人民币|以人民币列示")
_UNIT = re.compile(r"(?:人民币|单位:?)(百万元|万元|千元|元)(?![/股])")
_SCALES = {"元": 1, "千元": 1000, "万元": 10000, "百万元": 1000000}
_NPL = "npl_ratio"
_COVERAGE = "provision_coverage"
_PROFIT = "parent_holder_net_profit"


@dataclass(frozen=True, slots=True)
class BankReport:
    symbol: str
    year: int
    npl_ratio: Decimal
    prior_npl_ratio: Decimal
    provision_coverage: Decimal
    prior_provision_coverage: Decimal
    pagenos: dict[str, tuple[int, ...]]
    basis: str
    parent_holder_net_profit: Decimal | None = None
    prior_parent_holder_net_profit: Decimal | None = None


class _Row(NamedTuple):
    page: int
    text: str
    compact: str


class _Pair(NamedTuple):
    current: Decimal
    prior: Decimal
    pages: tuple[int, ...]


class _Witness(NamedTuple):
    current: Decimal
    change: Decimal
    pages: tuple[int, ...]
    relative: bool = False


class _Header(NamedTuple):
    row: int
    count: int
    change: int | None
    prior: int = 1


def _read(body):
    if (
        type(body) is not bytes or len(body) > MAX_BYTES
        or not body.startswith(b"%PDF-") or b"%%EOF" not in body[-1024:]
    ):
        raise ReportError("invalid_pdf")
    try:
        pdf = PdfReader(BytesIO(body))
        if pdf.is_encrypted:
            raise ReportError("encrypted_pdf")
        if not 1 <= len(pdf.pages) <= MAX_PAGES:
            raise ReportError("page_limit")
        size, rows = 0, []
        for i, page in enumerate(pdf.pages, 1):
            text = page.extract_text(extraction_mode="layout", layout_mode_scale_weight=2.3)
            size += len(text.encode("utf-8"))
            if size > MAX_TEXT:
                raise ReportError("text_limit")
            if not text.strip():
                contents = page.get_contents()
                if contents is not None and contents.get_data().strip():
                    raise ReportError("unreadable_page")
            if "\f" in text:
                raise ReportError("unreadable_page")
            for line in normalize("NFKC", text).replace("−", "-").splitlines():
                if line.strip():
                    rows.append(_Row(i, line, _compact(line)))
        return rows
    except ReportError:
        raise
    except Exception:
        raise ReportError("unreadable_pdf") from None


def _check_title(rows, i, year, issuers):
    """A running title can span several lines, never two physical pages."""
    row = rows[i]
    if not re.search("[2二]", row.compact):
        return
    parts = [r.compact for r in rows[i:i + 5] if r.page == row.page]
    block = "".join(parts)
    for title in _TITLE.finditer(block.translate(_YEAR_DIGITS)):
        if title.start() >= len(row.compact):
            break
        prefix = block[:title.start()]
        suffix = block[title.end():]
        previous = rows[i - 1].compact if i and rows[i - 1].page == row.page else ""
        # A running title can separate a numbered note from the edition of
        # the CSRC rule it cites on the preceding page.
        if (
            i >= 2 and row.page == rows[i - 1].page + 1
            and rows[i - 1].compact.isdigit()
            and rows[i - 2].compact.endswith("净资产收益率和每股收益的计算及披露》")
            and suffix.startswith("(2010年修订)要求计算。")
        ):
            suffix = suffix.removeprefix("(2010年修订)要求计算。")
        if (
            title[1] != str(year) or _REVISION.search(row.compact)
            or _VERSION_MARK.match(suffix) or _VERSION_MARK.match(previous)
        ):
            raise ReportError("conflicting_title")
        for k in range(i - 1, max(-1, i - 4), -1):
            if rows[k].page != row.page or not "银行股份有限公司".endswith(prefix):
                break
            prefix = rows[k].compact + prefix
        if issuer := _ISSUER.fullmatch(prefix):
            issuers.add(issuer[1])


def _identity(rows, symbol, year):
    intro = "".join(
        (" " if re.match(r"20[0-9]{2}年", r.compact) else "") + r.compact
        for r in rows[:180] if r.page <= 4
    )
    cover = intro.partition("重要提示")[0].partition("本年度报告摘要来自")[0][:1400]
    if re.search(r"本(?:公告|报告|文件)(?:为|是|系)(?:更正|修订|修正)后的?年度报告摘要", intro):
        raise ReportError("revised_or_indirect")
    if _REVISION.search(cover) or re.search("关于|子公司|附属公司|代为披露", cover):
        raise ReportError("revised_or_indirect")
    if (
        set(_TITLE.findall(cover.translate(_YEAR_DIGITS))) != {str(year)}
        or "银行股份有限公司" not in cover or "重要提示" not in intro
        or re.search(r"(?:年度报告|年报)(?:全文|摘要(?:公告|解读))", cover)
    ):
        raise ReportError("wrong_report")
    issuers = set()
    for r in rows:
        if r.page > 4 or "重要提示" in r.compact:
            break
        if m := _ISSUER.match(r.compact):
            issuers.add(m[1])
    codes = set()
    for i, r in enumerate(rows):
        _check_title(rows, i, year, issuers)
        if r.page <= 4:
            for m in _CODE.finditer(r.compact):
                if "优先股" not in r.compact[:m.start()]:
                    codes.add(m[1])
                    if re.match(r"[,、/][0-9]{6}(?![0-9])", r.compact[m.end():]):
                        raise ReportError("wrong_issuer")
            if m := _PROFILE.match(r.compact):
                codes.add(m[1])
            if m := _ORDINARY.match(r.compact):
                table = "".join(v.compact for v in rows[max(0, i - 3):i])
                if "股票简称股票代码" in table:
                    codes.add(m[1])
            if i == 0 and (m := re.fullmatch(
                r"([06][0-9]{5})[^0-9]+银行股份有限公司20[0-9]{2}年年度报告摘要", r.compact,
            )):
                codes.add(m[1])
            if re.fullmatch(
                r"证券代码\s+[06][0-9]{5}\s+[0-9]{4,5}(?:\s+[0-9]{4,6})+", r.text.strip(),
            ):
                if any(x.compact.startswith("A股H股境内优先股") for x in rows[max(0, i - 8):i]):
                    codes.add(r.text.split()[1])
    if codes != {symbol[:6]} or len(issuers) > 1 or any(s not in cover for s in issuers):
        raise ReportError("wrong_issuer")
    # A default applies across pages. Never infer it from a substring of a
    # negative declaration or from an exception naming a different metric.
    preamble = "".join(r.compact for r in rows[:220] if r.page <= 8)
    declarations = [m[0] for m in _DECLARATION.finditer(preamble)]
    if any(_SOLO.search(d) or re.search("仅|只限|不再采用|并非|均非", d) for d in declarations):
        raise ReportError("bank_only_or_mixed")
    return any(_AFFIRMATIVE.search(d) for d in declarations), bool(_CNY.search(preamble))


def _items(rows):
    """Only accept recognized complete labels followed by a separate numeric column."""
    for i, row in enumerate(rows):
        if not re.match(
            r"(?:信用风险|拨备|资产质量|风险抵补|不良|贷款拨备|贷款减值|归属|净利润\()",
            row.compact,
        ):
            continue
        # Some superscripts sort ahead of their label in PDF layout. An
        # isolated value row must have a matching definition on this report.
        if i and row.compact == "拨备覆盖率" and rows[i - 1].page == row.page:
            marker = re.fullmatch(r"\(([0-9]+)\)\s+([0-9].*)", rows[i - 1].text.strip())
            if marker and any(
                x.compact.startswith(f"({marker[1]})贷款减值准备余额除以不良贷款余额")
                for x in rows[i + 1:i + 32]
            ):
                yield i - 1, i, _COVERAGE, None, marker[2]
                continue
        prefix = ""
        for j in range(i, min(i + 3, len(rows))):
            line = rows[j].text
            for m in re.finditer(r"(?<!\S)(?=[+\-≤≥<>0-9]|\([0-9]|不适用)", line):
                desc = prefix + _compact(line[:m.start()])
                if re.fullmatch(r"拨备覆盖率[1-9]", desc) and any(
                    re.match(rf"^{desc[-1]}[.、](?:拨备覆盖率|贷款损失准备)", x.compact)
                    for x in rows[j + 1:j + 32]
                ):
                    desc = desc[:-1]
                label = _LABEL.fullmatch(desc)
                if label:
                    field = _NPL if label["npl"] else _COVERAGE if label["coverage"] else _PROFIT
                    text = line[m.start():].strip()
                    if (
                        re.fullmatch(r"[1-9]", text) and j + 1 < len(rows)
                        and re.match(r"[0-9]", rows[j + 1].compact)
                        and any(re.match(rf"^(?:注)?{text}[.、][^0-9]", x.compact)
                                for x in rows[j + 2:j + 20])
                    ):
                        j += 1
                        text = rows[j].text.strip()
                    if field == _PROFIT:
                        before = "".join(r.compact for r in rows[max(0, i - 3):i])
                        after = "".join(r.compact for r in rows[j + 1:j + 4])
                        if _PROFIT_PREFIX.search(before) or _PROFIT_SUFFIX.match(after):
                            break
                    yield i, j, field, label["unit"], text
                    break
            else:
                prefix += rows[j].compact
                if len(prefix) <= 25 and not re.search(r"[0-9,.。]", prefix):
                    continue
            break


def _adjusted(rows, at, year, field):
    """Use the adjusted comparative only if year, before/after and change align."""
    first = at - 1
    if first < 0:
        raise ReportError("ambiguous_adjustment")
    if len(_YEAR.findall(rows[first].text)) < 3 and first:
        first -= 1
    lines = rows[first:at]
    bare = not any(_YEAR.search(r.text) for r in lines)
    pattern = re.compile(r"(?<!\d)(20[0-9]{2})(?!\d)") if bare else _YEAR
    dates = sorted((m.start(), int(m[1])) for row in lines for m in pattern.finditer(row.text))
    change = [m.start() for row in lines if (m := _CHANGE.search(row.text))
              and m[0] != "增减"]
    caption = "".join(row.compact for row in lines)
    marks = [m.start() for m in re.finditer(r"调整[前后]", rows[at].text)]
    if (
        [y for _, y in dates] != [year, year - 1, year - 2]
        or len(change) != 1 or len(marks) not in (3, 5)
        or not dates[0][0] < marks[0] < dates[1][0] < marks[1] < change[0] < dates[2][0]
        or not marks[1] < marks[2] < dates[2][0]
        or len(marks) == 5 and not marks[2] < marks[3] < dates[2][0] < marks[4]
        or re.search(r"季|月|半年|重述", caption)
        or (field == _PROFIT) == ("年末" in caption or "百分点" in caption)
        or bare and not ("增长率(%)" in caption or "百分点" in caption)
    ):
        raise ReportError("ambiguous_adjustment")
    return _Header(first, 5 if len(marks) == 3 else 6, 3, 2)


def _restated(rows, h, year):
    """Current, restated prior, change, original prior, then older fiscal years."""
    lines = rows[h:h + 2]
    dates = sorted((m.start(), int(m[1])) for r in lines for m in _YEAR.finditer(r.text))
    markers = [m.start() for m in re.finditer("经重述|重述前", lines[-1].text)]
    changes = [m.start() for r in lines if (m := _CHANGE.search(r.text))]
    expected = [year, year - 1, year - 1] + list(range(year - 2, year - len(dates) + 1, -1))
    if (
        len(dates) not in (4, 6)
        or [y for _, y in dates] != expected
        or len(changes) != 1 or len(markers) != 2
        or not dates[0][0] < markers[0] < changes[0] < markers[1] < dates[3][0]
        or not dates[1][0] < changes[0] < dates[2][0]
        or not re.search(r"经重述.*重述前", lines[-1].compact)
        or re.search("季|月|半年|调整", "".join(r.compact for r in lines))
    ):
        raise ReportError("ambiguous_adjustment")
    return _Header(h, len(dates) + 1, 2)


def _header(rows, start, year, field):
    for h in range(start - 1, max(-1, start - 46), -1):
        if rows[start].page - rows[h].page > 1:
            break
        caption = rows[h].compact
        if re.fullmatch("调整前调整后调整后(?:调整前调整后)?", caption.replace("(1)", "")):
            return _adjusted(rows, h, year, field)
        if "经重述" in caption and "重述前" in caption:
            return _restated(rows, h - 1, year)
        line = re.sub(r"(?<![0-9])(20[0-9])\s+([0-9])(?=\s*年)", r"\1\2", rows[h].text)
        bare = _BARE_YEARS.fullmatch(line.strip())
        dates = list(re.finditer(r"(20[0-9]{2})", line) if bare else _YEAR.finditer(line))
        if len(dates) < 2:
            continue
        if (
            h and caption == f"项目{year}年{year - 1}年年增减(%)(重述后)"
            and rows[h - 1].compact == f"{year}年比{year - 1}{year - 2}年"
        ):
            if not dates[1].start() < rows[h - 1].text.index(str(year)) < (
                rows[h - 1].text.index(str(year - 2))
            ):
                raise ReportError("wrong_columns")
            return _Header(h - 1, 4, 2)
        if caption == f"项目{year}年{year - 1}年{year}年比{year - 1}{year - 2}年":
            if not re.fullmatch(r"(?:\(重述后\)[0-9])?年增减\(%\)(?:\(重述后\)[0-9])?",
                                rows[h + 1].compact):
                raise ReportError("wrong_columns")
            dates = [dates[0], dates[1], dates[-1]]
            line = re.sub(rf"{year}\s*年比\s*{year - 1}", "增减", line)
        if [int(d[1]) for d in dates] != list(range(year, year - len(dates), -1)):
            raise ReportError("wrong_columns")
        block = rows[h:start]
        joined = "".join(r.compact for r in block)
        if re.search("季度|半年|调整前|调整后|重述前|经重述|重列|本行本集团|本集团本行", joined):
            raise ReportError("ambiguous_columns")
        heading = rows[h].compact
        periods = joined.replace("12月31日", "")
        if field == _PROFIT:
            periods = periods.replace("1-12月", "")
        if re.search(r"[0-9]+月", periods):
            raise ReportError("not_year_end")
        if field == _PROFIT and ("年末" in heading or "12月31日" in heading):
            raise ReportError("profit_period")
        if field != _PROFIT and not re.search(
            r"年末|12月31日|监管指标|资产质量|主要财务指标\(%\)|不良贷款率|拨备覆盖率", joined,
        ):
            raise ReportError("not_year_end")
        change = _CHANGE.search(line)
        index = sum(d.start() < change.start() for d in dates) if change else None
        if h and not change and rows[h - 1].compact == "较上年同":
            x = len(rows[h - 1].text) - len(rows[h - 1].text.lstrip())
            index = sum(d.start() < x for d in dates)
            if "期变动(%)" not in heading + rows[h + 1].compact:
                raise ReportError("misplaced_change")
        if not change and "本报告期" in heading and "比上年" in rows[h + 1].compact:
            index = sum(d.start() < line.index("本报告期") for d in dates)
        if h and not change and rows[h - 1].compact.endswith("变化") and "(%)" in heading:
            index = sum(d.start() < rows[h - 1].text.index("变化") for d in dates)
        if index is not None and index < 2:
            raise ReportError("misplaced_change")
        return _Header(h, len(dates) + int(index is not None), index)
    raise ReportError("missing_header")


def _number(token):
    if token.startswith("(") and token.endswith(")") and token[1:2].isdigit():
        token = "-" + token[1:-1]
    token = token.removesuffix("%")
    if len(token) > 32 or not _NUMBER.fullmatch(token):
        raise ReportError("invalid_number")
    result = Decimal(token.replace(",", ""))
    if result.as_tuple().exponent < -4:
        raise ReportError("invalid_precision")
    return result


def _profit_scale(context, unit, cny):
    if re.search("美元|港元|外币|欧元|日元|币种:(?!人民币)", context):
        raise ReportError("foreign_currency")
    if not cny and "人民币" not in context + (unit or ""):
        raise ReportError("unknown_currency")
    units = set(_UNIT.findall(context.replace("人民币百万*元", "人民币百万元")))
    if unit:
        units.add(unit.strip("()").removeprefix("人民币"))
    if len(units) != 1 or not units <= _SCALES.keys():
        raise ReportError("unknown_scale")
    return _SCALES[units.pop()]


def _check_basis(rows, h, end, group):
    # A footnote about loan migration rates alone does not change the basis of
    # either asset-quality metric. Ambiguous exceptions must not pass.
    for k in range(max(0, h - 5), end):
        if _PARENT_STATEMENT.fullmatch(rows[k].compact) or _PARENT_STATEMENT.fullmatch(
            rows[k].compact + rows[k + 1].compact,
        ):
            raise ReportError("bank_only_or_mixed")
    if _SOLO.search("".join(r.compact for r in rows[:h])):
        raise ReportError("bank_only_or_mixed")
    scope = "".join(r.compact for r in rows[h:end + 14])
    for clause in re.split("[,;。]", scope):
        if _SOLO.search(clause) and not (
            "贷款迁徙率" in clause and "母公司口径" in clause
            and not re.search("不良贷款|拨备覆盖|其他指标|其余|均为|所有", clause)
        ):
            raise ReportError("bank_only_or_mixed")
    # Later notes can be pages away. Other sections often contain separate
    # comparisons of group vs bank capital and domestic branch statistics.
    after = "".join(r.compact for r in rows[end + 1:])
    # A later business review may quantify consumer loans excluding mortgages.
    # Do not apply this exclusion to a table unless it qualifies the indicators.
    after = re.sub(
        r"本行消费贷款\(不含按揭贷款\)总额(?=[0-9])", "本行消费贷款总额", after,
    )
    if _SUBSET_NOTE.search(scope) or _SUBSET_NOTE.search(after):
        raise ReportError("partial_portfolio")
    for clause in re.split("[;。]", after):
        for marker in _SOLO.finditer(clause):
            near = clause[max(0, marker.start() - 85):marker.end() + 45]
            if re.search(
                r"不良贷款(?:比)?率|拨备覆盖率|资产质量指标|其他指标均|其余指标|"
                r"以上指标|上述数据|财务数据及指标|不采用本集团|不按照合并|并非为本公司合并",
                near,
            ):
                raise ReportError("bank_only_or_mixed")
    if group or any(_LOCAL_GROUP.search(r.compact) for r in rows[max(0, h - 2):h + 1]):
        return
    for k in range(h - 1, max(-1, h - 52), -1):
        row = rows[k]
        heading = row.compact.rsplit("。", 1)[-1]
        if _GROUP_SECTION.match(heading) or _GROUP_SECTION.match(heading + rows[k + 1].compact):
            return
        if re.match(r"^[0-9]+\.[0-9]+(?![.0-9])[^0-9]+$", row.compact):
            break
    raise ReportError("unverified_group")


def _group_validation(rows, year):
    """Additional *checks* only. A paragraph never supplies a missing table cell."""
    text = "".join(r.compact for r in rows)
    offsets, size = [], 0
    for r in rows:
        size += len(r.compact)
        offsets.append(size)
    checks = {}
    for m in _GROUP_QUALITY.finditer(text):
        before = text[max(0, m.start() - 15):m.start()]
        if re.search(r"上(?:年|一)?$|前(?:年|一)?$|去年$|同期$", before):
            continue
        if (date := re.search(r"(20[0-9]{2})年,?$", before)) and int(date[1]) != year:
            continue
        last = None
        stated = {}
        for v in _STATED.finditer(m[0]):
            key = _NPL if v[1] == "不良贷款率" else _COVERAGE
            if key in stated:
                raise ReportError("conflicting_ratios")
            delta = Decimal(_POINTS.sub(lambda n: _DIRECTION[n[1]] + n[2], v[3])
                            if v[3] != "持平" else 0)
            stated[key] = (Decimal(v[2]), delta)
            last = v.end()
        if len(stated) != 2 or _SOLO.search(m[0][:last]) or re.search(
            "个人|对公|零售|公司贷款|境内|小微|分行|其中[:]|本行|集团外|集团内|不含", m[0][:last],
        ):
            continue
        if checks and any(checks[key][:2] != stated[key] for key in checks):
            raise ReportError("conflicting_ratios")
        end = bisect_right(offsets, m.start() + last - 1)
        part = rows[bisect_right(offsets, m.start()):end + 1]
        if "。" in m[0][:last] and not any("。拨备覆盖率" in r.compact for r in part):
            continue
        pages = tuple(sorted({r.page for r in part}))
        checks = {k: _Witness(*v, pages) for k, v in stated.items()}
    # Retain *each* profit statement, independently of the ratio notes. A second
    # contradictory witness must not cancel the first and restore a table cell.
    profits = []
    for m in _GROUP_PROFIT.finditer(text):
        before = text[max(0, m.start() - 210):m.start()]
        if (
            not re.search(rf"(?:报告期内|{year}年)[^季]{{0,205}}$", before)
            or re.search("境内|本行|单体|母行|普通股|除外|子公司|分行|季度", m["subject"])
        ):
            continue
        try:
            profit = _number(m["profit"]) * 100_000_000
            delta = _number(m["change"])
        except ReportError:
            continue
        relative = m["unit"] == "%"
        if not relative:
            delta *= 100_000_000
        if m["direction"] in ("下降", "减少"):
            delta = -delta
        part = rows[bisect_right(offsets, m.start()):bisect_right(offsets, m.end() - 1) + 1]
        pages = tuple(sorted({r.page for r in part}))
        profits.append(_Witness(profit, delta, pages, relative))
    return checks, profits


def _balance_validation(rows, year):
    """Confirm both dates using the consolidated balance sheet and five loan grades.

    The provision in the asset table excludes OCI. A note including OCI would
    require another independently disclosed balance, so cannot use this check.
    """
    if _QUALITY_NOTES not in "".join(r.compact for r in rows):
        return {}
    dates = "".join(f"{y}年12月31日" for y in (year, year - 1))
    three = dates + f"{year - 2}年12月31日"
    pages = set()

    def require(ok):
        if not ok:
            raise ReportError("unverified_balance_bridge")

    def unique(indices):
        match = list(indices)
        require(len(match) == 1)
        return match[0]

    def table(title, width):
        start = unique(i for i, r in enumerate(rows) if r.compact == title)
        block = rows[start:start + width]
        require(not _SOLO.search("".join(r.compact for r in block)))
        head = "".join(r.compact for r in block[1:4])
        require(head in {
            "人民币百万元,百分比除外项目" + dates + "金额占比(%)金额占比(%)",
            "人民币百万元,百分比除外" + dates + "项目金额占比(%)金额占比(%)",
        })
        pages.update(r.page for r in block[:4])
        return block[4:]

    def values(block, label, *, summary=False, note=None):
        line = unique(r for r in block if r.text.split()[0] == label)
        pages.add(line.page)
        tokens = line.text.split()[1:]
        if note is not None:
            require(len(tokens) == 4 and tokens[0] == note)
            tokens = tokens[1:]
            require(all(re.fullmatch(r"[0-9]+\.[0-9]{2}", v) for v in tokens))
        else:
            require(len(tokens) == (3 if summary else 4))
            tokens = tokens if summary else tokens[::2]
            require(all(re.fullmatch("[0-9,]+", v) for v in tokens))
        return tuple(_number(v) for v in tokens[:2])

    head = unique(i for i, r in enumerate(rows[:-1]) if r.compact == three
                  and rows[i + 1].compact == "报告期末数据(人民币百万元)")
    next_header = next((k for k in range(head + 2, min(len(rows), head + 32))
                        if len(_YEAR.findall(rows[k].text)) > 1), head + 32)
    overview = rows[head:next_header]
    pages.update(r.page for r in overview[:2])
    labels = (
        "资产总额", "负债总额", "归属于母公司股东的权益", "发放贷款和垫款总额",
        "贷款减值准备", "发放贷款和垫款净额",
    )
    summary = {key: values(overview, key, summary=True) for key in labels}
    assets = table("资产主要项目", 16)
    debts = table("负债主要项目", 16)
    equity = table("下表列示了于所示日期股东权益构成情况。", 16)
    loans = table("贷款五级分类分布情况", 15)
    for block, label, key in (
        (assets, "资产合计", "资产总额"), (debts, "负债合计", "负债总额"),
        (assets, "发放贷款和垫款总额", "发放贷款和垫款总额"),
        (assets, "减:贷款减值准备", "贷款减值准备"),
        (assets, "发放贷款和垫款净额", "发放贷款和垫款净额"),
        (loans, "合计", "发放贷款和垫款总额"),
    ):
        require(values(block, label) == summary[key])
    ownership = values(equity, "股东权益合计")
    minority = values(equity, "少数股东权益")
    # Bind the loan net amount to the same consolidated total that contains
    # both parent and non-controlling shareholders' equity.
    other_assets = tuple(values(assets, label) for label in (
        "金融投资", "现金及存放中央银行款项", "存放同业和拆出资金", "买入返售金融资产", "其他",
    ))
    grades = {name: values(loans, name) for name in
              ("正常", "关注", "不良贷款", "次级", "可疑", "损失", "小计", "应计利息")}
    head = unique(i for i, r in enumerate(rows[:-1]) if r.compact == three
                  and rows[i + 1].compact == "资产质量(%)")
    quality = rows[head:head + 5]
    notes = rows[head:head + 30]
    require(_QUALITY_NOTES in "".join(r.compact for r in notes))
    pages.update(r.page for r in notes if re.match(r"(?:8|9|10)、", r.compact))
    npl = values(quality, "不良贷款率", note="8")
    coverage = values(quality, "拨备覆盖率", note="9")
    provision = values(quality, "贷款拨备率", note="10")
    printed = unique(r for r in loans if r.text.split()[0] == "不良贷款")
    require(tuple(_number(v) for v in printed.text.split()[2::2]) == npl)

    for k in (0, 1):
        require(all(v[k] > 0 for v in summary.values()) and minority[k] > 0)
        require(summary["资产总额"][k] - summary["负债总额"][k] == ownership[k])
        require(summary["归属于母公司股东的权益"][k] + minority[k] == ownership[k])
        gross = summary["发放贷款和垫款总额"][k]
        reserve = summary["贷款减值准备"][k]
        require(gross - reserve == summary["发放贷款和垫款净额"][k])
        require(gross - reserve + sum(v[k] for v in other_assets) == summary["资产总额"][k])
        base, bad = grades["小计"][k], grades["不良贷款"][k]
        require(base > bad > 0 and reserve > 0)
        require(sum(grades[g][k] for g in ("次级", "可疑", "损失")) == bad)
        require(grades["正常"][k] + grades["关注"][k] + bad == base)
        require(base + grades["应计利息"][k] == gross)
        for numerator, denominator, target in (
            (bad, base, npl[k]), (reserve, bad, coverage[k]), (reserve, base, provision[k]),
        ):
            require((numerator * 100 / denominator).quantize(
                Decimal(".01"), rounding=ROUND_HALF_UP,
            ) == target)
    return {name: _Witness(v[0], v[0] - v[1], tuple(sorted(pages)))
            for name, v in ((_NPL, npl), (_COVERAGE, coverage))}


def _separate_regulatory_table(rows):
    # A second, explicitly bank-only regulatory table can legitimately differ
    # from the group figures. Only remove its marked row together with its note.
    out = []
    stop = 0
    for i, row in enumerate(rows):
        if i < stop:
            continue
        if re.match(r"拨备覆盖率≥[0-9]", row.compact):
            for k in range(i + 1, min(i + 9, len(rows))):
                excerpt = "".join(r.compact for r in rows[i + 1:k + 1])
                if _PARENT_NOTE.search(excerpt) and not re.search(
                    r"不良贷款率|归属|拨备覆盖率[0-9]", excerpt,
                ):
                    stop = k + 1
                    break
            if i < stop:
                continue
        out.append(row)
    return out


def _pair(rows, item, year, group, cny):
    i, j, field, unit, text = item
    h, count, change, prior_index = _header(rows, i, year, field)
    caption = "".join(r.compact for r in rows[h:i])
    if field == _PROFIT and re.search(
        r"年末|报告期末|12月31日", "".join(r.compact for r in rows[h:min(h+2, i)]),
    ):
        raise ReportError("profit_period")
    if re.search("季度|半年|第[一二三四]季|[1369]月末", caption):
        raise ReportError("not_year_end")
    if field != _PROFIT and (
        _NOT_SNAPSHOT.search(_WRAPPED_ROE.sub("扣非净资产收益率", caption))
        or any(_NOT_SNAPSHOT.fullmatch(r.compact) for r in rows[max(0, h - 2):h])
    ):
        raise ReportError("not_year_end")
    if any(_SUBSET.search(r.compact) for r in rows[max(0, h - 5):i]):
        raise ReportError("partial_portfolio")
    context = "".join(r.compact for r in rows[max(0, h - 2):i])
    _check_basis(rows, h, j, group)
    if re.search(r"监管标准|标准值|^指标监管指标", rows[h].compact):
        bound = _BOUND.match(text)
        if not bound:
            raise ReportError("missing_standard")
        text = text[bound.end():]
    if field != _PROFIT:
        text = _POINTS.sub(lambda m: _DIRECTION[m[1]] + m[2], text)
        text = re.sub(r"(?:与|较)上年末持平", "0", text)
    cells = re.sub(r"\s*(?:个百分点|%)", "%", text).split()
    if field == _COVERAGE and change == 2 and len(cells) == count - 1 and i:
        # A raised footnote marker and the signed change may share a line.
        # Require the definition, physical alignment, and an exact change.
        above = rows[i - 1]
        adjacent = re.fullmatch(r"\(([0-9]+)\)\s+(\([0-9]+\.[0-9]+\))", above.text.strip())
        positions = [m.start() for m in re.finditer(r"\S+", rows[i].text)]
        if (
            adjacent and above.page == rows[i].page and len(positions) == count == 4
            and positions[2] < above.text.index(adjacent[2]) < positions[3]
            and any(x.compact.startswith(
                f"注({adjacent[1]}):按客户贷款减值准备总额除以客户不良贷款总额计算"
            ) for x in rows[i + 1:i + 24])
            and _number(cells[0]) - _number(cells[1]) == _number(adjacent[2])
        ):
            cells.insert(change, adjacent[2])
    if len(cells) == count + 1 and re.fullmatch("[1-9]", cells[0]) and any(
        re.match(rf"^(?:注)?{cells[0]}[.、][^0-9]", x.compact) for x in rows[j + 1:j + 32]
    ):
        cells.pop(0)
    if len(cells) != count:
        raise ReportError("wrong_cell_count")
    values = [_number(c) if c not in ("-", "--", "—", "不适用") else None for c in cells]
    current, prior = values[0], values[prior_index]
    if current is None or prior is None:
        raise ReportError("missing_pair")
    profit = field == _PROFIT
    if profit:
        if any("%" in c for c in (cells[0], cells[prior_index])):
            raise ReportError("invalid_profit")
        scale = _profit_scale(context, unit, cny)
    else:
        scale = 1
        if unit not in (None, "(%)") or not (
            unit == "(%)" or _PERCENT.search(context)
            or all(c.endswith("%") for c in (cells[0], cells[prior_index]))
        ):
            raise ReportError("unknown_percentage_unit")
        if min(current, prior) < 0 or field == _NPL and max(current, prior) > 100:
            raise ReportError("invalid_ratio")
    with localcontext() as ctx:
        ctx.prec = 50
        if change is not None:
            delta = current - prior
            shown = values[change]
            if shown is None:
                if delta:
                    raise ReportError("missing_change")
            else:
                if profit:
                    if not prior:
                        raise ReportError("undefined_change")
                    delta = (delta * 100 / abs(prior)).quantize(shown, rounding=ROUND_HALF_UP)
                if delta != shown:
                    raise ReportError("inconsistent_change")
        result = current * scale, prior * scale
        if profit and any(v != v.quantize(Decimal(".01")) for v in result):
            raise ReportError("invalid_precision")
    return _Pair(*result, tuple(sorted({r.page for r in rows[i:j + 1]})))


def _reconciled_repeat(rows, item, year, original):
    """A subsidiary table may confirm an existing pair, never supply either value."""
    i, _, field, _, text = item
    if field == _NPL:
        context = "".join(r.compact for r in rows[max(0, i - 14):i])
        if (
            "本集团贷款按五级分类" not in context or "金额占比(%)金额占比(%)" not in context
            or f"{year}年12月31日{year - 1}年12月31日" not in context
            or _SOLO.search(context)
        ):
            return False
        return tuple(_number(v) for v in text.split()) == original[:2]
    if field != _PROFIT:
        return False
    for h in range(i - 1, max(-1, i - 26), -1):
        heading = rows[h].compact
        if not re.fullmatch(
            rf"(?:项目|\(人民币百万元\))?(?:{year}年{year - 1}年|报告期上年同期)"
            r"(?:(?:变动|增减|增\(减\))额(?:变动\(%\))?|增减\(%\))?", heading,
        ):
            continue
        context = "".join(r.compact for r in rows[max(0, h - 2):i])
        if _SOLO.search(context) or re.search("季度|重述|调整前|调整后", context):
            return False
        scale = _profit_scale(context, None, False)
        cells = tuple(_number(v) for v in text.split())
        amount = "额" in heading
        pct = "(%)" in heading
        if len(cells) != 2 + amount + pct:
            return False
        with localcontext() as ctx:
            ctx.prec = 50
            current, prior = cells[:2]
            if (current * scale, prior * scale) != original[:2]:
                return False
            delta = current - prior
            if amount and cells[2] != delta:
                return False
            if pct and (not prior or (delta * 100 / abs(prior)).quantize(
                cells[-1], rounding=ROUND_HALF_UP,
            ) != cells[-1]):
                return False
        return True
    return False


def parse(body: bytes, symbol: str, year: int) -> BankReport:
    """Parse annual end-of-year ratios. Omit both profits if either is unverified."""
    if (
        type(symbol) is not str or not re.fullmatch(r"(?:6[0-9]{5}\.SH|[03][0-9]{5}\.SZ)", symbol)
        or type(year) is not int or not 2016 <= year <= 2025
    ):
        raise ReportError("invalid_scope")
    with localcontext() as ctx:
        ctx.prec = 64
        return _parse(_read(body), symbol, year)


def _parse(rows, symbol, year):
    group, cny = _identity(rows, symbol, year)
    ratios, profits = _group_validation(rows, year)
    ratios = ratios or _balance_validation(rows, year)
    if ratios:
        rows = _separate_regulatory_table(rows)
    checks = {key: (witness,) for key, witness in ratios.items()}
    checks[_PROFIT] = profits
    profit_conflict_pages = set()
    found, conflicts = {}, set()
    for item in _items(rows):
        field = item[2]
        if field == _PROFIT and any(
            re.search(r"季度|1[-~]3月", row.compact)
            for row in rows[max(0, item[0] - 8):item[0]]
        ):
            continue
        label = "".join(r.compact for r in rows[item[0]:item[1] + 1])
        same_group = bool(ratios) and (
            field != _PROFIT or "归属于母公司股东" in label
            or bool(profits) and "归属于本行股东" in label
        )
        try:
            if field in found and _reconciled_repeat(rows, item, year, found[field]):
                continue
            pair = _pair(rows, item, year, group or same_group, cny)
        except ReportError:
            if field != _PROFIT:
                raise
            conflicts.add(field)
            continue
        for value, change, pages, relative in checks.get(field, ()):
            with localcontext() as ctx:
                ctx.prec = 50
                diff = pair.current - pair.prior
                if relative and pair.prior > 0:
                    diff = (diff * 100 / pair.prior).quantize(change, rounding=ROUND_HALF_UP)
            if pair.current != value or diff != change or relative and pair.prior <= 0:
                conflicts.add(field)
            pair = pair._replace(pages=tuple(sorted(set(pair.pages + pages))))
        if field == _PROFIT and profits and field in conflicts:
            profit_conflict_pages.update(pair.pages)
        if field in found and found[field][:2] != pair[:2]:
            conflicts.add(field)
        found.setdefault(field, pair)
    if conflicts - {_PROFIT}:
        raise ReportError("conflicting_ratios")
    if _NPL not in found or _COVERAGE not in found:
        raise ReportError("missing_ratios")
    if _PROFIT in conflicts:
        found.pop(_PROFIT, None)
    values, pages = {}, {}
    if profit_conflict_pages:
        pages["conflicting_" + _PROFIT] = tuple(sorted(profit_conflict_pages))
    for field, pair in found.items():
        values[field] = pair.current
        values["prior_" + field] = pair.prior
        pages[field] = pages["prior_" + field] = pair.pages
    return BankReport(symbol=symbol, year=year, pagenos=pages, basis="group", **values)
