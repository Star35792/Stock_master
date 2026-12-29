"""Read a board proposal from one authenticated annual summary, without later actions.

The original pilot types distinguish the annual board motion, explicit calendar-year
aggregate and each payment period. Only current and full_year below pass the additional
scope checks. An annual motion is never promoted to a full-year sum by subtraction.
"""

import re
from dataclasses import dataclass, replace
from datetime import date
from decimal import localcontext
from hashlib import sha256
from unicodedata import normalize

from app.data_sources import (
    annual_cash_proposal as pilot,
    annual_group_summary as group,
    annual_report_text as annual,
    bank_annual_text as bank,
)
from app.data_sources.annual_report_text import ReportError

_ISSUER = re.compile(r"^(?:[0-9]{6})?([\u4e00-\u9fffA-Za-z()]{2,45}?股份有限公司|中国移动有限公司)")
_CHANGE = re.compile(r"撤销|终止|变更为|暂不(?:进行)?(?:利润分配|分配|派发|分红)")
_STOP = re.compile(
    r"第[二三]节(?=[\u4e00-\u9fff])|二、(?:致股东|公司(?!董事会)|本行(?!董事会)|主要|基本)|"
    r"公司(?:简介|基本情况)|主要会计数据|股票简称|银行简介|公司信息|联系人和联系方式|"
    r"董事会决议通过的本报告期优先股利润分配预案"
)
_CUE = re.compile(
    pilot._CUE.pattern + r"|建议派发末期股利|董事会建议以[^。;]{0,55}每10股现金分红|"
    r"以届时实施权益分派股权登记日登记的普通股总股本为基数,向全体普通股股东每10股派发|"
    r"向股权登记日登记在册的全部普通股股东派发现金股利,每10股普通股派发"
)
_MIDDLE = re.compile(
    r"(每(?:10|1)?股(?:普通股)?(?:拟)?(?:派发|派送|派付|分派)?)"
    r"(末期|全年共计|全年累计)(?=(?:派发)?(?:现金)?(?:股息|红利|股利|分红))"
)
_FULL = re.compile(
    r"全年(?:度)?(?:派发|累计|现金|普通股|股息|股利|红利|分红|为|合计|拟|以|按|共计?)*"
    rf"(?:(?:人民币)?{pilot._NUM}亿元\()?$"
)
_PERIODS = {
    "interim": re.compile(rf"中期|半年度?|中间|{pilot._HALF}"),
    "special": re.compile(r"特[别殊](?:现金)?(?:分红|股息|股利|红利)|特别(?:利润)?分配"),
    "other_period": re.compile(r"季度|前三季|前九个月"),
    "annual": re.compile("全年"),
}


@dataclass(frozen=True, slots=True)
class Proposal(pilot.Proposal):
    current: pilot.Part | None
    full_year: pilot.Part | None
    period_flags: tuple[str, ...]
    rollup: pilot.Part | None

    @property
    def current_dps(self):
        return self.current.dps if self.current else None

    @property
    def full_year_dps(self):
        return self.full_year.dps if self.full_year else None

    @property
    def rollup_dps(self):
        return self.rollup.dps if self.rollup else None


def _identity(text, symbol, year, announced):
    if (
        type(symbol) is not str or not re.fullmatch(r"(?:6[0-9]{5}\.SH|0[0-9]{5}\.SZ)", symbol)
        or type(year) is not int or not 2019 <= year <= 2025
        or announced is not None and (type(announced) is not date or announced.year != year + 1)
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
    heading, prompt, _ = intro.partition("重要提示")
    if not prompt or re.search(r"本(?:报告|公告|文件)(?:为|系|是)(?:修订|更正)", intro[:1500]):
        raise ReportError("wrong_report")
    annual._check_running_titles(pages, symbol, year)
    if group.supports(symbol, year):
        group._cover(pages, symbol, year, announced)
        if symbol == "600028.SH":
            listing = (
                "SNPSNP股票上市上海证券交易所香港联合交易所纽约股票交易所伦敦股票交易所"
                if year <= 2021 else "股票上市证券交易所上海证券交易所香港联合交易所"
            )
            if "股票代码60002800386" + listing not in intro:
                raise ReportError("wrong_issuer")
        issuer = group._SCOPE[symbol][1]
    else:
        if "银行股份有限公司" in heading:
            bank._identity([
                bank._Row(i, line, annual._compact(line))
                for i, page in enumerate(pages, 1) for line in page.splitlines() if line.strip()
            ], symbol, year)
        else:
            annual._identity(next(p for p in pages if p.strip()), symbol, year, pages)
        lines = "\n".join(pages[:4]).partition("重要提示")[0].splitlines()
        names = {
            hit[1] for line in lines if (hit := _ISSUER.match(annual._compact(line)))
            and hit[1] in heading[:1400]
        }
        if len(names) != 1:
            raise ReportError("unclear_issuer_name")
        issuer = names.pop()
    if symbol in pilot.ISSUERS and pilot.ISSUERS[symbol] != issuer:
        raise ReportError("wrong_issuer")
    return pages, issuer


def _section(pages, issuer, year):
    chunks, positions = [], []
    header = re.compile(rf"(?:{re.escape(issuer)})?{year}{annual._SUMMARY}")
    for number, raw in enumerate(pages[:6], 1):
        lines = [annual._compact(line) for line in raw.splitlines() if line.strip()]
        for i, line in enumerate(lines):
            if i == len(lines) - 1 and line in (str(number), f"{number}/{len(pages)}"):
                continue
            if i < 3 and header.fullmatch(line):
                continue
            chunks.append(line)
            positions.extend([number] * len(line))
    text = "".join(chunks)
    first = text.index("重要提示") + len("重要提示")
    end = _STOP.search(text, first)
    stop = end.start() if end else len(text)
    if issuer == "华夏银行股份有限公司" and year in (2019, 2020):
        # Early summaries place the board motion after the contact profile.
        heading = text.find("2报告期主要业务简介", first)
        if heading != -1 and "1.5公司董事会建议以公司" in text[first:heading]:
            stop = heading
    cue = _CUE.search(text, first, stop)
    if not cue:
        return "", []
    start = max(first, text.rfind("。", first, cue.start()) + 1,
                text.rfind(";", first, cue.start()) + 1)
    if text[cue.start() - 3:cue.start()] == "1.5":
        start = cue.start()
    # The board can report money it expects to receive from a subsidiary
    # before proposing a separate payout to its own shareholders.
    if "联通红筹公司" in text[start:stop] and issuer == "中国联合网络通信股份有限公司":
        anchor = "据此,董事会建议,本公司对权益分派实施公告中确定的股权登记日"
        if text.count(anchor, start, stop) != 1:
            raise ReportError("unverified_issuer_dividend")
        start = text.index(anchor, start, stop)
    if stop - start > 5000:
        raise ReportError("ambiguous_proposal_section")
    return text[start:stop], positions[start:stop]


def _prepare(block, positions, year):
    """Move an embedded period label only within one page. Preserve every page offset."""
    def period(match):
        if positions[match.start()] != positions[match.end() - 1]:
            return match[0]
        return match[2] + match[1]

    text = _MIDDLE.sub(period, block)
    text = text.replace("不实施资本公积", "不进行资本公积")
    text = text.replace("特殊股息", "特别股息").replace("股息现金人民币", "现金股息人民币")
    text = text.replace("每10股派发普通股股息", "每10股普通股派发股息")
    # Fiscal-year-end capital is not a marker for a final dividend.
    text = re.sub(r"年末(?=(?:本行|公司)?(?:普通股)?总股)", "年 ", text)
    text = re.sub(r"(每(?:10)?股)(累计|共计|合计)(?=派)", r"\2\1", text)
    # A dated three-year policy is a separate sentence, not the proposed payment's period.
    text = re.sub(
        r"(?:自|从)20[0-9]{2}年起,?(?:公司)?三年内以现金方式分配的利润逐步提升|"
        r"20[0-9]{2}-20[0-9]{2}年度分红政策,|20[0-9]{2}年(?=限制性股票激励计划|资金需求)|"
        rf"占公司{year}年前三季度归母净利润的|与{year}年已实施的特别分红(?=合并计算)",
        lambda m: " " * len(m[0]), text,
    )
    if (
        f"根据上述两项利润分配方案,{year}年度公司将向全体股东共计每10股派发现金红利" in text
        and f"该利润分配方案为公司{year}年度利润分配的一部分" in text
    ):
        text = text.replace(f"{year}年前三季度利润分配方案", f"{year}年    利润分配方案")
    if len(text) != len(positions):
        raise ReportError("lost_page_boundary")
    return text


def _tax_scope(parts, scoped, flags, issues):
    # Only the explicit "含税，下同" in a single ordinary-share payout with
    # a complete arithmetically consistent decomposition can qualify later rates.
    kinds = [v.kind for v in parts]
    cumulative = kinds == ["annual_plan", "interim", "final"] and (
        "其中,已于" in scoped and "本次末期现金股利" in scoped
    )
    if (
        scoped.count("(含税,下同)") != 1 or re.search("不含税|税后|扣税后|优先股", scoped)
        or not cumulative and kinds not in (
            ["annual_plan", "interim", "annual"], ["final", "interim", "annual"],
        )
        or parts[0].tax != "gross" or parts[0].status != "proposed"
        or parts[1].status != "paid" or not any(p.tax == "unknown" for p in parts[1:])
        or any(p.tax not in ("gross", "unknown") for p in parts)
        or not all(p.per == 10 and p.amount is not None for p in parts)
    ):
        return parts
    a, b, c = (p.amount for p in parts)
    if not (a == b + c if cumulative else a + b == c):
        return parts
    pos = scoped.index("(含税,下同)")
    before = list(pilot._TERMS.finditer(scoped[:pos]))
    if len(before) != 1 or before[0].end() != pos or len(list(pilot._TERMS.finditer(scoped))) != 3:
        return parts
    flags.add("explicit_tax_carry")
    issues.discard("unverified_tax")
    return tuple(
        replace(p, tax="gross", dps=p.amount / p.per) if p.tax == "unknown" else p
        for p in parts
    )


def _payments(parts, scoped, year):
    """Confirm only previously implemented legs. Statement of a rate alone is not payment."""
    done = set()
    if re.search(
        rf"已于{year}年[0-9]{{1,2}}月完成{year}年特别分红利润分派,每(?:10)?股", scoped,
    ):
        done.add("special")
    if re.search(
        rf"{year}年半年度已完成(?:派发股息)?每(?:10)?股|"
        rf"已于{year + 1}年[0-9]+月[0-9]+日派发中期现金股利每10股|"
        rf"已于{year + 1}年[0-9]+月实施{year}年中期利润分配方案,每股", scoped,
    ):
        done.add("interim")
    return tuple(replace(p, status="paid") if p.kind in done else p for p in parts)


def _linked(parts, text, year, flags, issues, original):
    """Secondary templates require all three printed gross figures in the same unit."""
    if any(p.kind == "annual" for p in parts):
        return parts, None
    if (
        len(parts) == 2 and parts[0].kind == "final" and parts[1].kind == "interim"
        and f"叠加中期已派发的现金股息,{year}年度合计每10股" in text
    ):
        # The second amount is the printed sum, not a second reported interim rate.
        issues.add("missing_interim_rate")
        return (parts[0], replace(parts[1], kind="annual_rollup", status="aggregate")), None
    distinct = []
    for v in parts:
        if not any((p.kind, p.amount, p.per) == (v.kind, v.amount, v.per) for p in distinct):
            distinct.append(v)
    kinds = tuple(v.kind for v in distinct)
    order = None
    if kinds == ("interim", "annual_plan", "final") and (
        f"建议{year}年年度派发股息" in text and f"包含{year}年半年度已完成派发股息" in text
    ):
        order = 1, 0, 2
    elif kinds == ("annual_plan", "interim", "final") and (
        f"{year}年度现金股利为" in text and f"扣除{year}年半年度现金股利" in text
        and f"派发{year}年度末期现金股利" in text
        or "其中,已于" in text and "派发中期现金股利" in text and "本次末期现金股利" in text
    ):
        order = 0, 1, 2
    elif kinds == ("annual_plan", "interim", "annual_plan") and (
        f"{year}年度利润分配预案,拟每股" in text and f"其中,{year}年半年度已完成" in text
        and ",本次每股" in text
    ):
        order = 0, 1, 2
    elif kinds == ("interim", "annual_plan", "interim") and (
        f"{year}年度公司的现金分红(包括上述{year}年中期已分配的现金红利)总方案为每股" in text
    ):
        order = 2, 0, 1
    elif kinds == ("annual_plan", "special", "annual_plan") and (
        "合并计算" in text and f"{year}年度累计每10股" in text and distinct[1].status == "paid"
    ):
        order = 2, 1, 0
    elif kinds == ("interim", "final", "annual_plan") and (
        f"{year}年末期分红方案为" in text and f"即{year}年度累计每股" in text
    ):
        order = 2, 0, 1
    elif kinds == ("annual_plan", "annual_plan", "annual_plan") and (
        f"该利润分配方案为公司{year}年度利润分配的一部分" in text
        and f"《{year}年年度利润分配方案》,拟向全体股东" in text
        and f"根据上述两项利润分配方案,{year}年度公司将向全体股东共计每10股" in text
    ):
        order = 2, 0, 1
    if order is None:
        return parts, None
    total, earlier, last = (distinct[i] for i in order)
    if (
        not all(p.tax == "gross" and p.dps is not None for p in distinct)
        or len({p.per for p in distinct}) != 1
    ):
        issues.add("unverified_rollup")
        return parts, None
    if total.amount != earlier.amount + last.amount:
        issues.add("conflicting_annual_total")
        return parts, None
    flags.add("explicit_rollup")
    aggregate = replace(total, kind="annual_rollup", status="aggregate")
    updated = []
    for part in parts:
        if part is total:
            part = aggregate
        elif part is earlier and part.kind == "annual_plan":
            approved = re.search(rf"该方案已经{year + 1}年第.次临时股东大会审议批准", original)
            kind = "first_three_quarters" if f"{year}年前三季度" in original else "earlier_plan"
            part = replace(part, kind=kind, status="approved" if approved else "proposed")
        elif part is last and part.kind == "annual_plan":
            part = replace(part, kind="current_plan")
        updated.append(part)
    return tuple(updated), aggregate


def _explicit_full(scoped, full):
    candidates = []
    for hit in pilot._TERMS.finditer(scoped):
        if not _FULL.search(scoped[:hit.start()]):
            continue
        if hit["zero"]:
            candidates.append((None, None))
        else:
            candidates.append((pilot._number(hit["amount"]), int(hit["per"] or 1)))
    return candidates == [(full.amount, full.per)]


def _scope(block, issues):
    if pilot._REJECTED.search(block):
        issues.add("rejected_motion")
    if pilot._CHANGE.search(block) or _CHANGE.search(block):
        issues.add("unclear_revision")
    if re.search(r"(?:每(?:10)?股[0-9.]+|每(?:10)?股(?:派发)?(?:股息|现金)?[0-9.]+)港元", block):
        issues.add("other_currency")
    return {kind for kind, pattern in _PERIODS.items() if pattern.search(block)}


def _single(parts, kind, issues):
    values = [
        part for part in parts if part.kind == kind
        and (part.status != "paid" or kind == "interim") and part.dps is not None
    ]
    if len({part.dps for part in values}) > 1:
        issues.add("conflicting_terms")
        return None
    return values[0] if values else None


def _review(block, positions, year):
    issues = set()
    text = _prepare(block, positions, year)
    flags = _scope(block, issues)
    clauses = tuple(pilot._clauses(text, year, issues))
    scoped = "。".join(c[0] for c in clauses)
    parts, contexts = pilot._parts(clauses, positions, issues)
    parts = _payments(parts, scoped, year)
    parts = _tax_scope(parts, scoped, flags, issues)
    parts, rollup = _linked(parts, scoped, year, flags, issues, block)
    basis = pilot._basis(scoped, parts, issues)
    bonus = pilot._grant(scoped, issues, transfer=False)
    transfer = pilot._grant(scoped, issues, transfer=True)
    if transfer or bonus or "unknown_grant_basis" in issues:
        flags.add("stock_distribution")
    if not parts:
        issues.add("no_explicit_per_share_proposal")
    stages = ("annual_plan", "annual", "interim", "final", "special")
    terms = [_single(parts, stage, issues) for stage in stages]
    plan, full, interim, final, special = terms
    pilot._check_totals(parts, contexts, basis, issues)
    if full:
        if any(part and part.dps > full.dps for part in (interim, final, special)):
            issues.add("conflicting_annual_total")
        if interim and final and "special" not in flags and full.dps != interim.dps + final.dps:
            issues.add("conflicting_annual_total")
        if not _explicit_full(scoped, full):
            issues.add("unclear_annual_period")
            full = None
        elif (
            final and full.per != final.per and not interim
            and full.per is not None and final.per is not None
        ):
            # Do not silently change /share to /10 shares using the later payment.
            issues.add("unverified_annual_denominator")
            full = None
    current = final or _single(parts, "current_plan", issues)
    if not current and plan:
        if (
            full and interim and interim.status == "paid" and "special" not in flags
            and plan.dps + interim.dps == full.dps
        ):
            current = plan
        elif plan.status == "proposed" and re.search(
            r"扣除已派发的[^,。;]{0,20}中期现金股息后,本次每(?:10)?股|"
            r"本次利润分配方案为:拟向全体股东每(?:10)?股", scoped,
        ):
            current = plan
        elif len(parts) == 2 and any(p.kind == "special" and p.status == "paid" for p in parts):
            current = plan
        elif flags & {"interim", "special", "annual", "other_period"}:
            issues.add("ambiguous_current_period")
        else:
            current = plan
    terms[1] = full
    if any(k.startswith("conflicting") for k in issues):
        status = "conflict"
        current = full = rollup = None
        terms = [None] * len(stages)
    elif issues & {
        "unclear_revision", "split_amount", "different_fiscal_year", "other_currency",
        "other_period", "other_security", "conditional_terms", "already_paid", "rejected_motion",
    }:
        status = "unknown"
        current = full = rollup = None
        if issues & {"conditional_terms", "already_paid", "rejected_motion"}:
            terms = [None] * len(stages)
    elif not current and not full:
        status = "unknown"
    else:
        status = "zero" if all(not x or not x.dps for x in (current, full)) else "proposed"
    return (
        status, [v.dps if v else None for v in terms], basis, parts, bonus, transfer,
        current, full, tuple(sorted(flags)), tuple(sorted(issues)), rollup,
    )


def parse(text: str, symbol: str, year: int, *, announced: date | None = None) -> Proposal:
    pages, issuer = _identity(text, symbol, year, announced)
    block, positions = _section(pages, issuer, year)
    with localcontext() as ctx:
        ctx.prec = 80
        (
            status, values, basis, parts, bonus, transfer, current, full, flags, issues, extra,
        ) = _review(block, positions, year)
    return Proposal(
        symbol, year, issuer, status, *values, bonus, transfer,
        bool(re.search(r"(?:尚需|尚须|须经|需经|待|将提请)[^。;]{0,26}股东(?:大)?会", block)),
        basis, parts, tuple(sorted(set(positions))), sha256(block.encode()).hexdigest(),
        issues, current, full, flags, extra,
    )
