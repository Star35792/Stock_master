"""Companion audit of a closed set of same-day ABC annual report pairs.

This module has no I/O or fallback to another filing. It never supplies a
missing observation to the annual-summary parser. A new PDF version needs a
separate review of its identity, physical page numbers and column conventions.
Amounts in the evidence are CNY millions. Ratios are printed percentages.
"""

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, localcontext
from hashlib import sha256
from io import BytesIO
from typing import NamedTuple
from unicodedata import normalize

from pypdf import PdfReader

from app.data_sources.annual_report_text import ReportError

MAX_BYTES = 20_000_000


class Pair(NamedTuple):
    """Both columns are taken from the same filing, including any restatement."""

    current: Decimal
    prior: Decimal

    def plus(self, other):
        return Pair(self.current + other.current, self.prior + other.prior)

    def percent_of(self, base):
        if min(base) <= 0 or min(self) < 0:
            raise ReportError("invalid_ratio_base")
        with localcontext() as ctx:
            ctx.prec = 48
            return Pair(*(
                (n * 100 / d).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
                for n, d in zip(self, base, strict=True)
            ))


@dataclass(frozen=True, slots=True)
class Accounts:
    """Principal and gross are sums of note 6.1 categories for each entity.

    The group sums must also equal the five-grade table in both PDFs. The
    standalone sums are controls only. No standalone NPL rate is inferred.
    """

    assets: Pair
    liabilities: Pair
    equity: Pair
    profit: Pair
    principal: Pair
    accrued_interest: Pair
    gross_loans: Pair
    net_loans: Pair
    amortised_allowance: Pair
    oci_allowance: Pair

    @property
    def total_allowance(self):
        return self.amortised_allowance.plus(self.oci_allowance)

    def check(self):
        if self.liabilities.plus(self.equity) != self.assets:
            raise ReportError("unbalanced_accounts")
        if self.principal.plus(self.accrued_interest) != self.gross_loans:
            raise ReportError("inconsistent_principal")
        if self.net_loans.plus(self.amortised_allowance) != self.gross_loans:
            raise ReportError("inconsistent_net_loans")
        if min(*self.amortised_allowance, *self.oci_allowance, *self.principal) <= 0:
            raise ReportError("invalid_allowance")


@dataclass(frozen=True, slots=True)
class Quality:
    npl_ratio: Pair
    provision_coverage: Pair
    loan_provision_ratio: Pair

    def check(self, group, npl):
        if (
            npl.percent_of(group.principal) != self.npl_ratio
            or group.total_allowance.percent_of(npl) != self.provision_coverage
            or group.total_allowance.percent_of(group.principal) != self.loan_provision_ratio
        ):
            raise ReportError("inconsistent_group_ratios")


@dataclass(frozen=True, slots=True)
class CompanionAudit:
    symbol: str
    year: int
    announced: str
    summary_id: str
    full_id: str
    summary_sha256: str
    full_sha256: str
    group: Accounts
    standalone: Accounts
    parent_equity: Pair
    minority_equity: Pair
    parent_profit: Pair
    minority_profit: Pair
    nonperforming_loans: Pair
    quality: Quality
    summary_pages: dict[str, tuple[int, ...]]
    full_pages: dict[str, tuple[int, ...]]
    companion_only: bool = True

    @property
    def parent_holder_net_profit(self):
        return self.parent_profit.current * 1_000_000

    @property
    def prior_parent_holder_net_profit(self):
        return self.parent_profit.prior * 1_000_000

    def check(self):
        self.group.check()
        self.standalone.check()
        if (
            self.parent_equity.plus(self.minority_equity) != self.group.equity
            or self.parent_profit.plus(self.minority_profit) != self.group.profit
            or min(self.minority_equity) <= 0
        ):
            raise ReportError("unverified_consolidation")
        self.quality.check(self.group, self.nonperforming_loans)

    def reconcile(self, summary, quality):
        """Every compared amount and each printed rate must match in both years."""
        self.check()
        if quality != self.quality:
            raise ReportError("different_summary_ratios")
        for field in (
            "assets", "liabilities", "equity", "gross_loans", "net_loans", "principal",
            "accrued_interest", "profit", "amortised_allowance",
        ):
            if summary.get(field) != getattr(self.group, field):
                raise ReportError("different_summary_amount")
        for field in ("parent_equity", "minority_equity", "parent_profit", "nonperforming_loans"):
            if summary.get(field) != getattr(self, field):
                raise ReportError("different_summary_scope")


class _Filing(NamedTuple):
    announced: str
    summary_id: str
    full_id: str
    summary_sha256: str
    full_sha256: str
    summary_count: int
    full_count: int
    overview: int
    balance: int
    note: int
    grades: int


# Same-day mainland A-share filings. The issuer's later illustrated editions
# have different bytes and page offsets even where the printed amounts agree.
_FILINGS = {
    2021: _Filing(
        "2022-03-31", "1212749886", "1212749887",
        "2c4300d4c81461fb3b48fffb59e5174ac2303901b835cfc2f587cb2d757560ab",
        "34d601a0daa8e8c9e6a0f615b9fa534b6e851c0053e60f41bf704e7874f468f4",
        15, 437, 9, 195, 246, 72,
    ),
    2022: _Filing(
        "2023-03-31", "1216276173", "1216275777",
        "c6674a01b0cbf8a7238a90d860952bf188e5f4fc1aa3f3312bdc32cdb40e6be0",
        "b63b1f257b9e4cc7ba5c392fc6404b3c743129400b02895813698d580d71973f",
        14, 434, 9, 188, 237, 69,
    ),
    2023: _Filing(
        "2024-03-29", "1219445733", "1219445723",
        "b1d0ae5b3d2287ee7c2d882b503a3fd1ae6c5a9b0d64e62b2b3f200c1ad3d345",
        "e357e20edeabcf3f9a468f31d2415fa8a6b121f7fe25d96e5b87d6666aa957b4",
        15, 440, 9, 187, 238, 69,
    ),
    2024: _Filing(
        "2025-03-29", "1222943088", "1222943086",
        "b1c0e87cb3256517cf53c046ff350fe36dce760a60da263cf0d408eaa193710f",
        "377c245794096c5dc60bc70b64bf78add24eb17b838219dfc82fc466991ecce2",
        14, 424, 11, 167, 217, 77,
    ),
    2025: _Filing(
        "2026-03-31", "1225056224", "1225056196",
        "1c1e97269baec4e51c77d693ddcbd4ec99c7ea97ac1239b75c069ea331266ac2",
        "9353f9a05d9cdf19cabef785e4c633fbd29ab63e7933dcd3c472ca02bc691d83",
        14, 418, 10, 158, 208, 77,
    ),
}


def _document(body, expected):
    if (
        type(body) is not bytes or len(body) > MAX_BYTES
        or not body.startswith(b"%PDF-") or b"%%EOF" not in body[-1024:]
    ):
        raise ReportError("invalid_pdf")
    if sha256(body).hexdigest() != expected:
        raise ReportError("unverified_version")
    pdf = PdfReader(BytesIO(body))
    if pdf.is_encrypted or not 1 <= len(pdf.pages) <= 500:
        raise ReportError("invalid_pdf")
    return pdf


def _page(pdf, number):
    text = pdf.pages[number - 1].extract_text(
        extraction_mode="layout", layout_mode_scale_weight=2.3,
    )
    if not text.strip() or "\f" in text or len(text.encode("utf-8")) > 150_000:
        raise ReportError("unreadable_page")
    return tuple(
        " ".join(line.split())
        for line in normalize("NFKC", text).replace("−", "-").splitlines() if line.strip()
    )


def _require(condition, reason="unverified_layout"):
    if not condition:
        raise ReportError(reason)


def _compact(lines):
    return "".join("".join(lines).split())


def _amount(token):
    _require(re.fullmatch(r"(?:[0-9]{1,12}|[0-9]{1,3}(?:,[0-9]{3}){1,3})", token),
             "invalid_amount")
    return Decimal(token.replace(",", ""))


def _index(lines, label, *, data=False):
    matches = [i for i, row in enumerate(lines)
               if (row.startswith(label + " ") if data else _compact((row,)) == label)]
    _require(len(matches) == 1, "missing_or_repeated_row")
    return matches[0]


def _tokens(lines, label, count):
    tokens = lines[_index(lines, label, data=True)][len(label):].split()
    _require(len(tokens) == count, "misaligned_row")
    return tokens


def _annual(lines, year, label, note=None):
    # The two FY22 columns in the FY23 reports are before and after restatement.
    width = 4 if year == 2023 else 3
    cells = _tokens(lines, label, width + int(note is not None))
    if note is None:
        amounts = tuple(_amount(v) for v in cells)
    else:
        _require(cells[0] == str(note) and all(
            re.fullmatch(r"[0-9]{1,5}\.[0-9]{2}", v) for v in cells[1:]
        ), "invalid_ratio")
        amounts = tuple(Decimal(v) for v in cells[1:])
    return Pair(amounts[0], amounts[width - 2])


def _overview(assets, profits, quality, year):
    values = {}
    for rows, heading in (
        (assets, "报告期末数据(人民币百万元)"),
        (profits, "年度经营业绩(人民币百万元)"),
        (quality, "资产质量(%)"),
    ):
        k = _index(rows, heading)
        columns = _compact(rows[k - (2 if year == 2023 else 1):k])
        _require(re.findall("20[0-9]{2}年", columns) == [f"{year - n}年" for n in range(3)])
        _require(("调整前调整后" in columns) == (year == 2023), "ambiguous_restatement")
        if not heading.startswith("年度经营业绩"):
            _require(columns.count("12") == 3 and columns.count("31日") == 3)
    for key, label in (
        ("assets", "资产总额"), ("gross_loans", "发放贷款和垫款总额"),
        ("net_loans", "发放贷款和垫款净额"), ("liabilities", "负债总额"),
        ("parent_equity", "归属于母公司股东的权益"),
    ):
        values[key] = _annual(assets, year, label)
    values["profit"] = _annual(profits, year, "净利润")
    values["parent_profit"] = _annual(profits, year, "归属于母公司股东的净利润")
    ratios = Quality(
        _annual(quality, year, "不良贷款率", 8),
        _annual(quality, year, "拨备覆盖率", 9),
        _annual(quality, year, "贷款拨备率", 10),
    )
    return values, ratios


def _detail(lines, year, heading):
    index = _index(lines, heading) + 1
    dates = f"{year}年12月31日{year - 1}年12月31日"
    header = _compact(lines[index:index + 3])
    _require(header.count("项目") == 1 and header.replace("项目", "") ==
             f"人民币百万元,百分比除外{dates}金额占比(%)金额占比(%)")
    return lines[index + 3:]


def _detail_pair(lines, label):
    cells = _tokens(lines, label, 4)
    return Pair(_amount(cells[0]), _amount(cells[2]))


def _grades(lines, year, npl_ratio):
    loans = _detail(lines, year, "贷款五级分类分布情况")[:9]
    normal, watch, bad, substandard, doubtful, loss, principal, interest, gross = (
        _detail_pair(loans, name) for name in
        ("正常", "关注", "不良贷款", "次级", "可疑", "损失", "小计", "应计利息", "合计")
    )
    cells = _tokens(loans, "不良贷款", 4)
    _require(
        normal.plus(watch).plus(bad) == principal
        and substandard.plus(doubtful).plus(loss) == bad
        and principal.plus(interest) == gross
        and cells[1::2] == [str(v) for v in npl_ratio]
        and bad.percent_of(principal) == npl_ratio,
        "inconsistent_five_grades",
    )
    return principal, interest, gross, bad


def _ratio_notes(notes, year):
    oci = "其中贷款减值准备余额包括核算至其他综合收益项下的票据与福费廷的减值准备余额"
    _require(
        "8、不良贷款余额(不含应计利息)除以发放贷款和垫款总额(不含应计利息)。" in notes
        and "9、贷款减值准备余额除以不良贷款余额(不含应计利息)," + oci in notes
        and "10、贷款减值准备余额除以发放贷款和垫款总额(不含应计利息)," + oci in notes,
        "unverified_oci_scope",
    )
    if year == 2023:
        _require("并对2022年度财务报表相关信息进行了调整" in notes, "ambiguous_restatement")
    if year == 2021:
        _require("根据上述指标口径调整了比较期数据" in notes, "ambiguous_restatement")


def _summary(pdf, year):
    cover = _compact(_page(pdf, 1)[:5])
    _require(
        cover.startswith("中国农业银行股份有限公司")
        and cover.endswith(f"(A股股票代码:601288){year}年度报告摘要一、重要提示"),
        "wrong_summary",
    )
    p3, p4 = _page(pdf, 3), _page(pdf, 4)
    profits = p3 + p4[:1] if year == 2024 else p3
    values, ratios = _overview(p3, profits, p4, year)
    _ratio_notes(_compact(p4 + (_page(pdf, 5)[:2] if year == 2024 else ())), year)
    balance_page = 12 if year == 2023 else 11
    balance = _detail(_page(pdf, balance_page), year, "资产主要项目")
    if year == 2025:
        _require(balance[2] == "值准备 -")
        a, dash, b = _tokens(balance, "减:以摊余成本计量的贷款减", 3)
        _require(dash == "-")
        impairment = Pair(_amount(a), _amount(b))
    else:
        impairment = _detail_pair(balance, "减:贷款减值准备")
        _require(impairment == _annual(p3, year, "贷款减值准备"), "inconsistent_allowance")
    values["amortised_allowance"] = impairment
    equity = _detail(_page(pdf, balance_page + 1), year, "下表列示了于所示日期股东权益构成情况。")
    values["minority_equity"] = _detail_pair(equity, "少数股东权益")
    values["equity"] = _detail_pair(equity, "股东权益合计")
    loan_page = 15 if year == 2023 else 14
    grades = _page(pdf, loan_page)
    if year == 2022:
        grades = _page(pdf, 13)[-3:-1] + grades
    principal, interest, gross, bad = _grades(grades, year, ratios.npl_ratio)
    values.update(principal=principal, accrued_interest=interest, nonperforming_loans=bad)
    _require(
        gross == values["gross_loans"] == _detail_pair(balance, "发放贷款和垫款总额")
        and values["net_loans"] == _detail_pair(balance, "发放贷款和垫款净额")
        and values["net_loans"].plus(impairment) == gross
        and values["liabilities"].plus(values["equity"]) == values["assets"]
        and values["parent_equity"].plus(values["minority_equity"]) == values["equity"],
        "summary_conflict",
    )
    return values, ratios, {
        "balance": (3, balance_page), "equity": (3, balance_page + 1),
        "profit": (3, 4) if year == 2024 else (3,),
        "quality": (4, 5) if year == 2024 else (4,),
        "loans": (13, 14) if year == 2022 else (loan_page,),
    }


def _four(rows, label):
    """Require one entire label and four cells. Some labels span two PDF lines."""
    found = []
    for i, row in enumerate(rows):
        tokens = row.split()
        if len(tokens) < 5:
            continue
        name = "".join(tokens[:-4])
        if name == label or (i and _compact((rows[i - 1], name)) == label):
            found.append(tokens[-4:])
    _require(len(found) == 1, "missing_or_repeated_row")
    return found[0]


def _signed(v):
    return -_amount(v[1:-1]) if v.startswith("(") and v.endswith(")") else _amount(v)


def _both(rows, label, *, deduction=False, nil=False):
    values = []
    for token in _four(rows, label):
        value = Decimal(0) if token == "-" and nil else _signed(token)
        _require(value <= 0 if deduction else value >= 0, "wrong_amount_sign")
        values.append(-value if deduction else value)
    return Pair(*values[:2]), Pair(*values[2:])


def _minority(rows, label):
    current, prior, *bank = _four(rows, label)
    _require(bank == ["-", "-"], "mixed_consolidation")
    return Pair(_signed(current), _signed(prior))


def _group_and_bank_header(text, year, *, income=False):
    years = f"{year}年{year - 1}年" * 2
    if income:
        columns = ("附注七" + years,)
    else:
        statement = "附注" + years + "七" if year == 2023 else years + "附注七"
        columns = tuple(x + "12月31日" * 4 for x in (statement, years + "注", years))
    _require(sum(text.count("本集团本行" + c) for c in columns) == 1, "wrong_columns")


def _statements(pdf, year, start):
    assets, debt, equity, profits = [_page(pdf, p) for p in range(start, start + 4)]
    for j, rows in enumerate((assets, debt, equity, profits)):
        income = j == 3
        title = "合并利润表和利润表" if income else "合并资产负债表和资产负债表"
        header = _compact(rows[:8])
        _require(
            header.startswith("中国农业银行股份有限公司" + title)
            and f"{year}年" + ("度" if income else "12月31日") in header
            and "金额单位均为人民币百万元" in header, "wrong_statement",
        )
        _group_and_bank_header(header, year, income=income)
        if year == 2023:
            _require("(已重述)(经审计)" in header, "ambiguous_restatement")
    books = {
        "assets": _both(assets, "资产总计"),
        "liabilities": _both(debt, "负债合计"),
        "equity": _both(equity, "股东权益合计"),
        "net_loans": _both(assets, "发放贷款和垫款6"),
        "profit": _both(profits, "五、净利润"),
    }
    parent_equity, bank_equity = _both(equity, "归属于母公司股东权益合计")
    parent_profit, bank_profit = _both(profits, "-归属于母公司股东的净利润")
    _require(
        _both(equity, "负债和股东权益总计") == books["assets"]
        and bank_equity == books["equity"][1] and bank_profit == books["profit"][1],
        "inconsistent_bank_columns",
    )
    return books, {
        "parent_equity": parent_equity, "parent_profit": parent_profit,
        "minority_equity": _minority(equity, "少数股东权益"),
        "minority_profit": _minority(profits, "-少数股东损益"),
    }


def _stage(rows, label, *, deduction=False):
    # Dashes in the stage breakdown are nil only when the remaining stages
    # exactly reproduce the separately printed, non-empty total.
    first, second, third, total = _four(rows, label)
    cells = tuple(_signed(v) if v != "-" else Decimal(0) for v in (first, second, third))
    amount = _signed(total)
    _require(
        sum(cells) == amount and (max(cells) <= 0 if deduction else min(cells) >= 0),
        "inconsistent_loss_stages",
    )
    return -amount if deduction else amount


def _loss_tables(notes, year):
    """Read group and bank schedules separately for each of the two fiscal years."""
    schedules = {}
    for page in notes:
        for i, label in enumerate(page):
            entity = _compact((label,))
            if entity not in ("本集团", "本行"):
                continue
            block = page[i:i + 14]
            date = _compact(block[1:2])
            header = _compact(block[2:5])
            _require(
                "阶段一阶段二阶段三" in header and "合计" in header
                and "整个存续期预期信用损失" in header and (entity, date) not in schedules,
                "wrong_loss_columns",
            )
            prefix = "以摊余成本计量的发放贷款和垫款"
            other = "以公允价值计量且其变动计入其他综合收益的发放贷款和垫款"
            gross = _stage(block, prefix + "余额")
            allowance = _stage(block, "减:损失准备", deduction=True)
            carrying = _stage(block, prefix + "账面价值")
            fair = _stage(block, other)
            oci = _stage(block, other + "损失准备", deduction=True)
            _require(gross - allowance == carrying, "inconsistent_amortised_cost")
            schedules[entity, date] = (gross, allowance, carrying, fair, oci)
    dates = (f"{year}年12月31日", f"{year - 1}年12月31日")
    required = {(entity, date) for entity in ("本集团", "本行") for date in dates}
    _require(set(schedules) == required, "wrong_loss_dates")
    return tuple(
        tuple(Pair(*(schedules[entity, date][column] for date in dates)) for column in range(5))
        for entity in ("本集团", "本行")
    )


def _stage_scope(year, gross, carrying, principal, interest, cost):
    # In the FY21 note, only the comparative stage schedule omits accrued
    # interest. No other column may use this presentation or omit interest.
    omitted = Pair(Decimal(0), interest.prior if year == 2021 else Decimal(0))
    _require(
        gross.plus(omitted) == principal.plus(interest) and carrying.plus(omitted) == cost,
        "inconsistent_stage_scope",
    )


def _loan_note(pdf, year, pages, books):
    notes = [_page(pdf, p) for p in pages]
    if year == 2021:
        _require(
            _compact(_page(pdf, 209)[:4]) ==
            "中国农业银行股份有限公司财务报表附注2021年度(除另有注明外,金额单位均为人民币百万元)",
            "wrong_loan_note",
        )
    first = notes[0]
    caption = _compact(first[:9])
    _require("6.发放贷款和垫款6.1按计量方式分析" in caption)
    _group_and_bank_header(caption, year)
    _require("6.2按损失准备的评估方式分析" in _compact(notes[1]))
    for rows in notes:
        header = _compact(rows[:3])
        _require(
            header.startswith(f"中国农业银行股份有限公司截至{year}年12月31日止年度财务报表")
            and (year == 2021 or "金额单位均为人民币百万元" in header),
            "wrong_loan_note",
        )
    split = _index(first, "(1)以摊余成本计量")
    top, bottom = first[:split], first[split:]
    _require(_both(top, "合计") == books["net_loans"], "inconsistent_loan_note")
    cost = _both(top, "以摊余成本计量(1)")
    other = _both(top, "以公允价值计量且其变动计入其他综合收益(2)")
    trading = (
        _both(top, "以公允价值计量且其变动计入当期损益(3)", nil=True)
        if year == 2021 else (Pair(Decimal(0), Decimal(0)),) * 2
    )
    principal_cost = _both(bottom, "合计")
    interest = _both(bottom, "应计利息")
    charges = _both(bottom, "减:损失准备", deduction=True)
    _require(
        _both(bottom, "以摊余成本计量的发放贷款和垫款账面价值") == cost,
        "inconsistent_amortised_cost",
    )
    detail = notes[1] if year <= 2023 else bottom
    _group_and_bank_header(_compact(detail), year)
    if year >= 2024:
        detail = detail[_index(detail, "(2)以公允价值计量且其变动计入其他综合收益"):]
    if year == 2021:
        _require(_both(detail, "对公贷款和垫款", nil=True) == trading, "inconsistent_trading")
    bills = _both(detail, "票据贴现")
    advances = _both(detail, "贷款和垫款")
    for j, (gross, allowance, carrying, fair, oci) in enumerate(_loss_tables(notes, year)):
        _stage_scope(year, gross, carrying, principal_cost[j], interest[j], cost[j])
        _require(
            allowance == charges[j] and other[j] == fair == bills[j].plus(advances[j])
            and cost[j].plus(fair).plus(trading[j]) == books["net_loans"][j],
            "inconsistent_loan_note",
        )
        amounts = {key: values[j] for key, values in books.items()}
        principal = principal_cost[j].plus(fair).plus(trading[j])
        yield Accounts(
            **amounts, principal=principal,
            accrued_interest=interest[j], gross_loans=principal.plus(interest[j]),
            amortised_allowance=allowance, oci_allowance=oci,
        )


def _full(pdf, year, plan):
    cover = _compact(_page(pdf, 1))
    _require(cover == f"中国农业银行股份有限公司(A股股票代码:601288){year}年度报告",
             "wrong_full_report")
    first = _page(pdf, plan.overview)
    second = _page(pdf, plan.overview + 1)
    _ratio_notes(_compact(second), year)
    overview, quality = _overview(first, first, second, year)
    if year != 2025:
        overview["amortised_allowance"] = _annual(first, year, "贷款减值准备")
    grades = _page(pdf, plan.grades)
    grade_pages = (plan.grades,)
    if year == 2021:
        _require(grades[-1] == "71", "invalid_continuation")
        grades = grades[:-1] + _page(pdf, plan.grades + 1)
        grade_pages += (plan.grades + 1,)
    principal, interest, gross, bad = _grades(grades, year, quality.npl_ratio)
    overview.update(principal=principal, accrued_interest=interest)
    _require(overview["gross_loans"] == gross, "inconsistent_five_grades")
    books, owner = _statements(pdf, year, plan.balance)
    notes = tuple(range(plan.note, plan.note + (4 if year <= 2023 else 3)))
    group, standalone = _loan_note(pdf, year, notes, books)
    for key, value in overview.items():
        expected = owner[key] if key in owner else getattr(group, key)
        _require(value == expected, "different_full_amount")
    pages = {
        "overview": (plan.overview, plan.overview + 1),
        "balance": tuple(range(plan.balance, plan.balance + 3)),
        "profit": (plan.balance + 3,),
        "loans": grade_pages,
        "loss_note": notes,
    }
    if year == 2021:
        pages["note_units"] = (209,)
    return group, standalone, owner, bad, quality, pages


def verify(body: bytes, symbol: str, year: int, summary: bytes) -> CompanionAudit:
    """Check a reviewed full report and its exact same-date summary, in memory.

    The date identifies the source pair. It confers no point-in-time eligibility,
    and this diagnostic never reads or modifies the summary-only results.
    """
    if (
        type(symbol) is not str or symbol != "601288.SH"
        or type(year) is not int or year not in _FILINGS
    ):
        raise ReportError("invalid_scope")
    plan = _FILINGS[year]
    try:
        with localcontext() as ctx:
            ctx.prec = 48
            pdf = _document(body, plan.full_sha256)
            brief = _document(summary, plan.summary_sha256)
            _require(len(pdf.pages) == plan.full_count and len(brief.pages) == plan.summary_count,
                     "wrong_page_count")
            values, ratios, brief_pages = _summary(brief, year)
            group, bank, owner, bad, quality, pages = _full(pdf, year, plan)
            evidence = CompanionAudit(
                symbol=symbol, year=year, announced=plan.announced, summary_id=plan.summary_id,
                full_id=plan.full_id, summary_sha256=plan.summary_sha256,
                full_sha256=plan.full_sha256,
                group=group, standalone=bank, **owner, nonperforming_loans=bad,
                quality=quality, summary_pages=brief_pages, full_pages=pages,
            )
            evidence.reconcile(values, ratios)
            return evidence
    except ReportError:
        raise
    except Exception:
        raise ReportError("unreadable_filing") from None
