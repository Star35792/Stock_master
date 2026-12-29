"""Announced cash proposals in eight issuers' original FY23–25 summaries.

Use only the supplied filing. Catalogue identity, release time, amendments and
first local visibility must be verified separately. No ex-date or payment is
inferred here. A board proposal for the year is not a full-year sum.
"""

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, localcontext
from hashlib import sha256
from unicodedata import normalize

from app.data_sources import (
    annual_group_summary as group,
    annual_report_text as annual,
    bank_annual_text as bank,
)
from app.data_sources.annual_report_text import ReportError

ISSUERS = {
    "000001.SZ": "平安银行股份有限公司",
    "601288.SH": "中国农业银行股份有限公司",
    "601398.SH": "中国工商银行股份有限公司",
    "601939.SH": "中国建设银行股份有限公司",
    "000002.SZ": "万科企业股份有限公司",
    "000333.SZ": "美的集团股份有限公司",
    "600519.SH": "贵州茅台酒股份有限公司",
    "600028.SH": "中国石油化工股份有限公司",
}


@dataclass(frozen=True, slots=True)
class Part:
    kind: str
    status: str
    per: int | None
    amount: Decimal | None
    tax: str
    dps: Decimal | None
    pages: tuple[int, ...]
    total_cash: Decimal | None = None
    total_unit: str | None = None
    total_approximate: bool | None = None


@dataclass(frozen=True, slots=True)
class Basis:
    total_shares: int | None
    excluded_shares: int | None
    eligible_shares: int | None
    total_cash: Decimal | None
    adjustment: str | None
    record_date_basis: bool
    total_kind: str | None


@dataclass(frozen=True, slots=True)
class Proposal:
    symbol: str
    year: int
    issuer: str
    status: str
    annual_plan_dps: Decimal | None
    annual_dps: Decimal | None
    interim_dps: Decimal | None
    final_dps: Decimal | None
    special_dps: Decimal | None
    bonus_per_share: Decimal | None
    transfer_per_share: Decimal | None
    approval_pending: bool
    basis: Basis
    parts: tuple[Part, ...]
    pagenos: tuple[int, ...]
    evidence_sha256: str
    issues: tuple[str, ...]


_STOP = re.compile(
    r"第[二三]节|二、(?:公司|本行|本集团|主要|基本)|公司(?:简介|基本情况)|"
    r"主要会计数据|股票简称|银行简介|公司信息|联系人和联系方式"
)
_HALF = r"20[0-9]{2}年1月1日至(?:20[0-9]{2}年)?6月30日"
_CUE = re.compile(
    r"(?:普通股|年度)?(?:利润分配|股利分配|分红派息)(?:的)?(?:方案|预案|拟|建议)|"
    r"董事会(?:审议通过|建议|提议|拟)[^。;]{0,85}?(?:分配|股利|红利|股息|派发)|"
    r"(?:建议派发|拟派发|末期)(?:末期)?(?:普通股)?现金(?:股利|股息|红利)|"
    rf"{_HALF}(?:期间)?的?现金股息|"
    r"20[0-9]{2}年度(?:本)?公司不(?:再)?(?:派发|进行利润分配)|"
    r"(?:公司|本行)(?:拟|计划)[^。;]{0,55}?(?:分配|股利|红利|股息|派发)"
)
_NUM = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?"
_CASH = r"(?:现金(?:红利|股利|股息|分红)|红利|股利|股息|派息)"
_TERMS = re.compile(
    r"(?:每(?P<per>10|1)?股(?:普通股|A股)?(?:拟|另)?"
    r"(?:派发|派送|派付|派|分配|分派|发放)?(?:特别)?(?:人民币)?"
    rf"(?:{_CASH}|现金)?(?:为|计|共)?(?:人民币)?|"
    rf"(?P<reverse>{_CASH})(?:为)?(?:人民币)?)(?P<amount>{_NUM})元"
    rf"(?(reverse)/股|(?:人民币)?(?:{_CASH}|现金)?(?:人民币)?)"
    r"(?P<tax>\((?:人民币[,、]?)?(?:含税|税前|税后|扣税后|不含税)(?:,下同)?\))?"
    r"|(?P<zero>不(?:再)?(?:拟|进行|向全体股东)?(?:派发|派送|分配|发放|实施|派付)?"
    rf"(?:{_CASH}|利润分配|分红))"
)
_PERIOD = re.compile(
    rf"(?P<annual>全年(?:度)?|全年度合计)|(?P<interim>中期|半年度?|中间|{_HALF})"
    r"|(?P<final>末期|年末(?!的?(?:总?股本|股份))|下半年度?)"
    r"|(?P<special>特别(?:现金)?(?:分红|股息|股利|红利))"
)
_CHANGE = re.compile(r"取消|更正|修订|撤回|作废|尚未制定|暂缓|尚未确定")
_REJECTED = re.compile(
    r"否决|驳回|不予(?:通过|批准|采纳)|"
    r"(?<!尚)(?:未|没有)(?:能)?(?:予|获(?:得)?[^,。;]{0,24}|经)?(?:董事会|董事局|股东(?:大)?会)?"
    r"(?:表决|审议)?(?:通过|批准|采纳|同意)"
)
_DATE = r"于(?:20[0-9]{2}年)?[0-9]{1,2}月(?:[0-9]{1,2}日)?"
_SUBJECT = (
    r"(?:(?:该|本次|上述|该项|本期)(?:款项|分红|现金红利|分配|分配方案|方案|议案|"
    r"利润分配方案|权益分派|股利|股息)?)?"
)
_PAID = re.compile(
    rf"已(?:经)?(?:{_DATE})?(?:全部|全额)?(?:实施|按|派|发放|分派|支付|分配|"
    r"完成(?:每|派发|分配|实施|支付|分派))|"
    rf"(?:^|,){_SUBJECT}(?:{_DATE})?(?:全部|全额)?"
    r"(?:分配|分红|派发|派付|支付|实施|发放)(?:完毕|完成)"
)
_CONDITIONAL = re.compile(
    r"假如|假设|模拟|示例|不代表|不意味着|并非|不能理解为|不排除|"
    r"不低于|不高于|不超过|不少于|至多|至少|分红政策要求|"
    r"若|如果|倘|如(?:满足|实现|达到|完成|符合|达成)|"
    r"(?:达到|实现|完成|满足)[^。;]{0,16}(?:目标|条件)(?:后|时|方可|才)|"
    r"以[^。;]{0,28}(?:盈利|利润|业绩)[^。;]{0,15}为(?:前提|条件)"
)
_FIXED_RATE = re.compile(
    r"(?:若|如果)(?:公司)?(?:派息股数|股本|总股本)(?:发生)?(?:变化|变动|改变),"
    r"(?:则)?(?:保持|维持)(?:每股|每10股)(?:现金)?(?:分红|派息|分配)(?:比例|金额)?不变"
)
_CONDITION_TARGET = re.compile(
    r"(?:盈利|利润|业绩|分红|派发|分配)(?:要求|目标|指标|条件|门槛)|达到盈利"
)
_FOREIGN = re.compile(r"港元|美元|港币|美金|外币|欧元|HKD|USD", re.I)
_OTHER = re.compile(r"优先股|永续债|其他权益工具|子公司|附属公司|基金份额|模拟派息")
_NON_A = re.compile(r"[HB]股|港股|外资股", re.I)
_SHARED_A = re.compile(
    r"(?:A股(?:股东)?(?:及|和|与|、)[HB]股|[HB]股(?:股东)?(?:及|和|与|、)A股)"
    r"(?:股东)?(?:均|同样)?(?:按|以)?(?=每(?:10|1)?股)", re.I,
)
_SHARE = rf"({_NUM})([万亿]?)股"
_ELIGIBLE = r"(?<![0-9,.])" + _SHARE + r"(?:作为|为)(?:分配|分红)?基数"
_SCALE = {"": 1, "万": 10_000, "亿": 100_000_000}
_TOTAL = re.compile(
    r"(?P<label>(?:合计|共计|总计|共)(?:拟)?(?:分配|派发|派送|分派)?(?:现金)?"
    r"(?:红利|股利|股息|分红)?|(?:现金(?:红利|股利|股息|分红)?)?总额)(?:为|:)?"
    rf"(?P<approx>约(?:为)?|预计)?(?:人民币)?(?P<approx2>约)?"
    rf"(?P<value>{_NUM})(?P<unit>[万亿]?元)"
)
_ZERO = Decimal(0)


def _identity(text, symbol, year):
    if (
        type(symbol) is not str or symbol not in ISSUERS
        or type(year) is not int or not 2023 <= year <= 2025
    ):
        raise ReportError("invalid_scope")
    if type(text) is not str or not text.strip() or len(text) > annual.MAX_TEXT:
        raise ReportError("invalid_text")
    try:
        if len(text.encode()) > annual.MAX_TEXT:
            raise ReportError("text_limit")
    except UnicodeError:
        raise ReportError("invalid_text") from None
    pages = normalize("NFKC", text).rstrip("\f").split("\f")
    if len(pages) > annual.MAX_PAGES:
        raise ReportError("page_limit")
    intro = annual._compact("".join(pages[:4]))
    cover, prompt, _ = intro.partition("重要提示")
    if not prompt or ISSUERS[symbol] not in cover[:1400]:
        raise ReportError("wrong_issuer")
    if "银行" in ISSUERS[symbol]:
        bank._identity([
            bank._Row(i, line, annual._compact(line))
            for i, page in enumerate(pages, 1) for line in page.splitlines() if line.strip()
        ], symbol, year)
    else:
        annual._check_running_titles(pages, symbol, year)
        if symbol == "600028.SH":
            group._cover(pages, symbol, year, None)
            if "股票代码60002800386股票上市证券交易所上海证券交易所香港联合交易所" not in intro:
                raise ReportError("wrong_issuer")
        else:
            annual._identity(next(p for p in pages if p.strip()), symbol, year, pages)
    return pages


def _section(pages, symbol, year):
    """Remove only the reviewed running title and page numbers. Keep physical offsets."""
    chunks, positions = [], []
    for page, raw in enumerate(pages[:6], 1):
        lines = [annual._compact(line) for line in raw.splitlines() if line.strip()]
        for i, line in enumerate(lines):
            if i == len(lines) - 1 and line in (str(page), f"{page}/{len(pages)}"):
                continue
            if i < 3 and re.fullmatch(
                rf"(?:{ISSUERS[symbol]})?{year}{annual._SUMMARY}", line,
            ):
                continue
            chunks.append(line)
            positions.extend([page] * len(line))
    text = "".join(chunks)
    first = text.index("重要提示") + len("重要提示")
    end = _STOP.search(text, first)
    section = text[first:end.start() if end else None]
    cue = _CUE.search(section)
    if not cue:
        return "", []
    start = max(section.rfind("。", 0, cue.start()), section.rfind(";", 0, cue.start())) + 1
    block = section[start:]
    if len(block) > 5000:
        raise ReportError("ambiguous_proposal_section")
    return block, positions[first + start:first + len(section)]


def _number(token):
    if len(token) > 28:
        raise ReportError("invalid_amount")
    return Decimal(token.replace(",", ""))


def _value_set(values, issues):
    unique = set(values)
    if len(unique) > 1:
        issues.add("conflicting_terms")
    return next(iter(unique)) if len(unique) == 1 else None


def _total(text, issues, *, labelled=False):
    totals = set()
    for hit in _TOTAL.finditer(text):
        if not re.search(_CASH + "|现金", hit["label"]):
            if labelled or text[:hit.start()].rsplit(",", 1)[-1] not in ("", "即"):
                continue
        before, after = text[:hit.start()], text[hit.end():]
        if after.startswith(("(税后)", "(扣税后)", "(不含税)")):
            continue
        approximate = (
            hit["approx"] or hit["approx2"] or before.endswith(("约", "预计", "估计"))
            or after.startswith(("左右", "(约)"))
        )
        scale = _SCALE[hit["unit"][:-1]]
        # Multiplication preserves the printed token's exponent, including zeros.
        totals.add((_number(hit["value"]) * scale, hit["unit"], bool(approximate)))
    if len(totals) > 1:
        issues.add("ambiguous_cash_total")
    return next(iter(totals)) if len(totals) == 1 else (None, None, None)


def _basis(text, parts, issues):
    def scaled(pattern, *, shares=False):
        candidates = []
        for count, unit in re.findall(pattern, text):
            n = _number(count) * _SCALE[unit]
            if shares and (n <= 0 or n != int(n)):
                issues.add("invalid_share_count")
            else:
                candidates.append(int(n) if shares else n)
        return _value_set(candidates, issues)

    total = scaled(r"总股本(?:为|共|计)?" + _SHARE, shares=True)
    excluded = scaled(
        r"(?:扣除|剔除)[^,。;股]{0,20}(?:库存股|回购[^,。;]{0,18}?)" + _SHARE, shares=True,
    )
    eligible = scaled(_ELIGIBLE, shares=True)
    if excluded and re.search(_SHARE + r"后为基数", text):
        eligible = None
    if total and (
        (excluded and excluded >= total)
        or (eligible and (eligible > total or excluded and total - excluded != eligible))
    ):
        issues.add("conflicting_base")
    # A full-year aggregate and a final proposal can each have a different
    # total. Never combine the two or treat either as a per-share amount.
    current = {
        (part.kind, part.total_cash) for part in parts
        if part.kind in ("annual_plan", "final") and part.total_cash is not None
        and part.status != "paid"
    }
    kind, cash = next(iter(current)) if len(current) == 1 else (None, None)
    if not parts:
        cash, _, _ = _total(text, issues, labelled=True)
    adjust = _value_set((
        k for k, pattern in (
            ("fixed_dps", r"(?:每股|分配比例|分红比例)[^,。;]{0,12}不变"),
            ("fixed_total", r"(?:分配|分红|派息|现金红利)总额不变"),
        ) if re.search(pattern, text)
    ), issues)
    return Basis(total, excluded, eligible, cash, adjust, "股权登记日" in text, kind)


def _grant(text, issues, *, transfer):
    word = "转增" if transfer else "送(?:红)?股"
    values = []
    if re.search(r"不(?:进行|以)?(?:资本)?(?:公积金?)?" + word, text):
        values.append(_ZERO)
    label = r"转增(?:股本)?" if transfer else r"送(?:红股|股)?"
    for m in re.finditer(r"(?:每(10|1)?股)?" + label + rf"({_NUM})股", text):
        amount = _number(m[2])
        if not amount or m[0].startswith("每"):
            values.append(amount / int(m[1] or 1))
        else:
            issues.add("unknown_grant_basis")
    return _value_set(values, issues)


def _clauses(text, year, issues):
    """Keep amounts, denominators and stock terms under the same scope filters."""
    different_year = False
    non_a = False
    for sentence in re.finditer(r"[^。;]+", text):
        clause = sentence[0]
        security = _SHARED_A.sub("A股", clause)
        if _NON_A.search(security):
            non_a = True
        elif re.search("A股", security, re.I):
            non_a = False
        dates = {int(y) for y in re.findall(r"(20[0-9]{2})年(?![0-9]+月)", clause)}
        for interval in re.finditer(_HALF, clause):
            dates.update(int(y) for y in re.findall(r"(20[0-9]{2})年", interval[0]))
        if dates:
            different_year = bool(dates - {year})
        if re.search("上年度|上年同期|上年末|去年|前年度", clause):
            different_year = True
        key = None
        if different_year:
            key = "different_fiscal_year"
        elif re.search(r"季度|[0-9]月[0-9]{1,2}日至", _PERIOD.sub("", clause)):
            key = "other_period"
        elif non_a or _OTHER.search(clause):
            key = "other_security"
        elif _FOREIGN.search(clause):
            key = "other_currency"
        elif _CONDITIONAL.search(_FIXED_RATE.sub("", clause)):
            key = "conditional_terms"
        if key:
            if _TERMS.search(clause) or (
                key == "conditional_terms" and _CONDITION_TARGET.search(clause)
            ):
                issues.add(key)
            continue
        yield sentence


def _same_leg(after, kind):
    # The following total or payment can describe another period even if
    # that period has no accompanying per-share amount.
    after = re.split(r"其中|加上|叠加|连同|包含|另派|考虑已", after, maxsplit=1)[0]
    for marker in _PERIOD.finditer(after):
        if marker.lastgroup != kind:
            boundary = after.rfind(",", 0, marker.start())
            return after[:boundary if boundary >= 0 else marker.start()]
    return after


def _paid(before, after, following, kind):
    if _PAID.search(before) or _PAID.search(after.lstrip(",")):
        return True
    if not following or _TERMS.search(following):
        return False
    if any(m.lastgroup != kind for m in _PERIOD.finditer(following)):
        return False
    return bool(re.match(_SUBJECT + r"(?:已|于|全部|实施|派付|派发|支付)", following)
                and _PAID.search(following))


def _neighbor(sentences, n, direction):
    """Do not bridge a stripped, out-of-scope clause or a second rate."""
    if not 0 <= n + direction < len(sentences):
        return ""
    here, other = sentences[n], sentences[n + direction]
    left, right = (here, other) if direction > 0 else (other, here)
    if left.end() + 1 != right.start() or _TERMS.search(other[0]):
        return ""
    return other[0]


def _local_scope(previous, following, before, after, kind):
    """Join adjacent fragments only on an explicit same-motion reference."""
    if re.search(_ELIGIBLE + "$", previous) and not _PERIOD.search(previous):
        before = previous + "," + before
    if (
        following and not _PERIOD.search(following)
        and (ref := re.match(r"(?:上述|本次|该)(?:利润分配|分红)?(?:预案|方案)的?", following))
        and _TOTAL.match(following[ref.end():])
    ):
        after += "," + following[ref.end():]
    return before, _same_leg(after, kind)


def _parts(sentences, positions, issues):
    parts, contexts = [], []
    for n, sentence in enumerate(sentences):
        clause = sentence[0]
        if not re.search(_CASH + "|利润分配|不分红|现金", clause):
            continue
        hits = list(_TERMS.finditer(clause))
        for i, hit in enumerate(hits):
            before = clause[hits[i - 1].end() if i else 0:hit.start()]
            after = clause[hit.end():hits[i + 1].start() if i + 1 < len(hits) else None]
            before = re.split(r",(?=本次|董事会建议|本行董事会建议)", before)[-1]
            markers = list(_PERIOD.finditer(before))
            tail = re.split(r",|其中|加上|连同|另派", after)[0]
            marker = _PERIOD.search(hit[0]) or (
                markers[-1] if markers else _PERIOD.search(tail)
            )
            kind = marker.lastgroup if marker else "annual_plan"
            if hit["zero"] and "不再" in hit[0]:
                kind = "final"
            if markers and (i or len(markers) > 1):
                boundary = before.rfind(",", 0, markers[-1].start())
                if boundary >= 0 and (
                    _PAID.search(before[:boundary]) or i and not re.search(_ELIGIBLE, before)
                ):
                    before = before[boundary + 1:]
            following = _neighbor(sentences, n, 1) if i == len(hits) - 1 else ""
            if len(hits) == 1:
                before, suffix = _local_scope(
                    _neighbor(sentences, n, -1), following, before, after, kind,
                )
            else:
                suffix = _same_leg(after, kind)
            paid = _paid(before, suffix, following, kind)
            if (
                kind == "annual_plan" and i == len(hits) - 1
                and re.match(r",本(?:次|年度?)末期(?:现金)?(?:股息|红利|股利|分红)", after)
                and _PAID.search(after)
            ):
                paid = True
            if paid and kind in ("final", "annual_plan", "annual"):
                issues.add("already_paid")
            start = sentence.start() + hit.start()
            stop = sentence.start() + hit.end()
            pages = tuple(sorted(set(positions[start:stop])))
            if hit["zero"]:
                part = Part(kind, "paid" if paid else "zero", None, None, "not_applicable",
                            _ZERO, pages, *_total(suffix, issues))
                parts.append(part)
                contexts.append(before + suffix)
                continue
            if len(pages) != 1:
                issues.add("split_amount")
                continue
            per = int(hit["per"] or 1)
            if (unit := re.match(r"/([0-9]+)?股", after)) and (unit[1] or "1") != str(per):
                issues.add("conflicting_units")
                continue
            amount = _number(hit["amount"])
            if i + 1 < len(hits) and re.fullmatch(r",?(?:折合|即|相当于|合计为)", after):
                other = hits[i + 1]
                if other["amount"] and amount / per != (
                    _number(other["amount"]) / int(other["per"] or 1)
                ):
                    issues.add("conflicting_units")
            tax = hit["tax"] or (before[-2:] if before.endswith(("税前", "税后")) else "")
            if ("含税" in tax and "不含税" not in tax) or "税前" in tax:
                basis = "gross"
            elif tax:
                basis = "net"
            else:
                basis = "unknown"
            if not re.search(_CASH + "|现金", hit[0] + before[-30:] + tail[:30]):
                continue
            status = "stated" if kind == "interim" else "proposed"
            if paid:
                status = "paid"
            elif kind == "annual":
                status = "aggregate"
            dps = amount / per if basis == "gross" else None
            if dps is None:
                issues.add("unverified_tax")
            totals = _total(suffix, issues)
            if not i and totals[0] is None and all(
                m.lastgroup == kind for m in _PERIOD.finditer(before)
            ):
                totals = _total(before, issues, labelled=True)
            parts.append(Part(kind, status, per, amount, basis, dps, pages, *totals))
            contexts.append(before + suffix)
    return tuple(parts), tuple(contexts)


def _check_totals(parts, contexts, basis, issues):
    """Use the expressly scoped base. Never carry it between different periods."""
    rates = {p.kind: p.dps for p in parts if p.dps is not None and p.status != "paid"}
    plan, final = rates.get("annual_plan"), rates.get("final")
    if plan is not None and final is not None and plan != final and not any(
        p.kind == "interim" and p.dps is not None and plan == p.dps + final for p in parts
    ):
        issues.add("conflicting_current_period")
    relevant = rates.keys() & {"annual", "annual_rollup"} or rates.keys() & {
        "annual_plan", "final", "current_plan",
    }
    if basis.eligible_shares and relevant and not any(
        part.kind in relevant and re.search(_ELIGIBLE, context)
        for part, context in zip(parts, contexts, strict=True)
    ):
        issues.add("unverified_share_period")
    for part, context in zip(parts, contexts, strict=True):
        if (
            part.dps is None or part.total_cash is None or part.total_approximate
            or not part.total_unit or not basis.eligible_shares
        ):
            continue
        if not re.search(_ELIGIBLE, context) or re.search(
            r"(?:约|预计|估计)(?:为)?" + _ELIGIBLE, context,
        ):
            continue
        scale = _SCALE[part.total_unit[:-1]]
        precision = Decimal(1).scaleb(part.total_cash.as_tuple().exponent)
        printed = part.total_cash / scale
        exact = part.dps * basis.eligible_shares / scale
        if exact.quantize(precision, rounding=ROUND_HALF_UP) != printed:
            issues.add("conflicting_cash_total")


def parse(text: str, symbol: str, year: int) -> Proposal:
    """Read evidence only. Missing terms and proposed amounts never create payment events."""
    pages = _identity(text, symbol, year)
    block, positions = _section(pages, symbol, year)
    issues = set()
    with localcontext() as ctx:
        ctx.prec = 80
        sentences = tuple(_clauses(block, year, issues))
        scoped = "。".join(v[0] for v in sentences)
        parts, contexts = _parts(sentences, positions, issues)
        basis = _basis(scoped, parts, issues)
        bonus = _grant(scoped, issues, transfer=False)
        transfer = _grant(scoped, issues, transfer=True)
        stages = ("annual_plan", "annual", "interim", "final", "special")
        amounts = [
            _value_set((
                p.dps for p in parts if p.kind == k and p.dps is not None
                and (p.status != "paid" or k == "interim")
            ), issues)
            for k in stages
        ]
        plan, full, interim, final, special = amounts
        if full is not None:
            if any(c is not None and c > full for c in (interim, final)):
                issues.add("conflicting_annual_total")
            if (
                interim is not None and final is not None and special is None
                and full != interim + final
            ):
                issues.add("conflicting_annual_total")
        _check_totals(parts, contexts, basis, issues)
    if _REJECTED.search(block):
        issues.add("rejected_motion")
    if _CHANGE.search(block):
        issues.add("unclear_revision")
    if not parts:
        issues.add("no_explicit_per_share_proposal")
    if any(k.startswith("conflicting") for k in issues):
        status = "conflict"
        amounts = [None] * len(stages)
    elif issues & {
        "unclear_revision", "split_amount", "rejected_motion", "conditional_terms", "already_paid",
    }:
        status = "unknown"
        amounts = [None] * len(stages)
    elif all(x is None for x in (plan, full, final, special)):
        status = "unknown"
    else:
        status = "zero" if all(x in (None, 0) for x in amounts) else "proposed"
    return Proposal(
        symbol, year, ISSUERS[symbol], status, *amounts, bonus, transfer,
        bool(re.search(r"(?:尚需|尚须|须经|需经|待|将提请)[^。;]{0,26}股东(?:大)?会", block)),
        basis, parts, tuple(sorted(set(positions))), sha256(block.encode()).hexdigest(),
        tuple(sorted(issues)),
    )
