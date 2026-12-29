"""Same-summary companion checks for previously incomplete annual bank reports.

This is an audit against a closed list of source versions. The frozen summary
parser remains authoritative for its own experiment. No external data, calendar
or cross-year backfill is available to this module.
"""

import re
from dataclasses import replace
from decimal import ROUND_HALF_UP, Decimal, localcontext
from hashlib import sha256

from app.data_sources import bank_annual_text as summary
from app.data_sources.annual_report_text import ReportError

# Only the reviewed raw versions. The FY19 CEB negative control has no
# separately printed prior coverage ratio and cannot produce an observation.
_VERSIONS = {
    ("600015.SH", 2024): "280f5213aaa84fea6a699d6a65de88df02826587b52f201c318a7a0d437c483f",
    ("600015.SH", 2025): "1294f225f56f4719f17fe2d7527cec64b21d34bd0ad2b01b151fdf77c4ff3300",
    ("601818.SH", 2019): "6c35e8d4c41a799ef76739c028013ee2592471d9a20e9b758a63a4a83be73d33",
    ("601818.SH", 2020): "880998bd3c242d5b444da952427eaa7698794b9a8c22c4565b832432a85fded1",
    ("601818.SH", 2021): "06e6f90c724df16f7e0136019e83b0a63a4251cdb0ddbdfea0ae1f6e4236ca65",
    ("601818.SH", 2022): "cce0f6d96ac0fdcc56a8cf6e5261bdf4a3bfa2ad0cc55a068dbde5c07d34e026",
    ("601818.SH", 2023): "dae343dd184ef4849c1933a467b0f267f446d2015dca72e780624f23ae8c54cc",
    ("601818.SH", 2024): "6ca451535398396dae4ed7df67f27914ecd7f2453caee52c2f9db62dcbd5104c",
    ("601818.SH", 2025): "f9408b045f4596fc1fcfa1aef1de9cfeae2b5ef61140110e620afca6dc51e343",
}
_CEB = "归属于本行股东的净利润"
_HXB = "归属于上市公司股东的净利润"


def _version(symbol, year):
    if type(symbol) is not str or type(year) is not int or (symbol, year) not in _VERSIONS:
        raise ReportError("invalid_scope")
    return _VERSIONS[symbol, year]


def attribution(symbol: str, year: int) -> str:
    """Classify a successful check. Neither route proves minority income separately."""
    _version(symbol, year)
    if year == 2019:
        raise ReportError("missing_ratios")
    return "group_narrative" if symbol == "600015.SH" else "same_statement"


def _require(ok, reason):
    if not ok:
        raise ReportError(reason)


def _amount(token):
    _require(
        re.fullmatch(r"(?:[0-9]{1,12}|[0-9]{1,3}(?:,[0-9]{3}){1,3})", token),
        "invalid_amount",
    )
    return Decimal(token.replace(",", ""))


def _signed(token):
    if token.startswith("(") and token.endswith(")"):
        return -_amount(token[1:-1])
    if token.startswith("-"):
        return -_amount(token[1:])
    return _amount(token)


def _rate(current, prior):
    _require(prior > 0, "invalid_rate_base")
    return ((current - prior) * 100 / prior).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)


def _one(rows, pattern):
    matches = [i for i, r in enumerate(rows) if re.fullmatch(pattern, r.compact)]
    _require(len(matches) == 1, "missing_or_repeated_row")
    return matches[0]


def _join(rows):
    return "".join(r.compact for r in rows)


def _row(rows, label):
    return rows[_one(rows, label + r"[0-9][0-9,.()\-]*")]


def _change(cell):
    _require(re.fullmatch(r"(?:-?[0-9]{1,4}\.[0-9]{2}|\([0-9]{1,4}\.[0-9]{2}\))", cell),
             "invalid_change")
    return -Decimal(cell[1:-1]) if cell.startswith("(") else Decimal(cell)


def _profit_pair(row, label, *, annual):
    """Read two printed amounts and verify the signed percentage or amount change."""
    tokens = row.text.split()
    width = 4 if annual else 3
    _require("".join(tokens[:-width]) == label, "wrong_profit_label")
    current, prior, change, *older = tokens[-width:]
    pair = _amount(current), _amount(prior)
    if annual:
        _amount(older[0])
        _require(_rate(*pair) == _change(change), "conflicting_profit_rate")
    else:
        _require(pair[0] - pair[1] == _signed(change), "conflicting_profit_change")
    return pair


def _two_tables(main, breakdown, label):
    """Check the printed total and attribution independently in two annual tables."""
    pairs = {}
    for name in ("净利润", label):
        annual, details = (_row(rows, name) for rows in (main, breakdown))
        pair = _profit_pair(annual, name, annual=True)
        _require(pair == _profit_pair(details, name, annual=False), "conflicting_profit_tables")
        pairs[name] = pair
    return pairs["净利润"], pairs[label]


def _quarters(block, label, amount):
    item = block[_one(block, label + r"[0-9][0-9,]*")]
    parts = item.text.split()
    _require("".join(parts[:-4]) == label, "wrong_quarters")
    _require(sum(map(_amount, parts[-4:])) == amount, "inconsistent_quarters")
    return item.page


def _statement(rows, label, *, both_changes=False):
    signed = label == "营业外收支净额"
    row = rows[_one(rows, label + r"[0-9,()\-]+")] if signed else _row(rows, label)
    cells = row.text.split()
    width = 4 if both_changes else 3
    _require("".join(cells[:-width]) == label, "misaligned_statement")
    current, prior, change, *pct = cells[-width:]
    convert = _signed if signed else _amount
    pair = convert(current), convert(prior)
    _require(pair[0] - pair[1] == _signed(change), "conflicting_statement_delta")
    if pct:
        _require(_rate(*pair) == _change(pct[0]), "conflicting_statement_rate")
    return pair


def _financials(main, details, *, both_changes=False):
    annual = _profit_pair(_row(main, "利润总额"), "利润总额", annual=True)
    tax = "所得税" if both_changes else "所得税费用"
    before, charge, net = (
        _statement(details, label, both_changes=both_changes)
        for label in ("利润总额", tax, "净利润")
    )
    _require(
        annual == before and all(before[i] - charge[i] == net[i] for i in (0, 1)),
        "inconsistent_tax",
    )
    return net


def _match_note(text, name, pair, *, amount):
    """Bind a printed amount and signed change to the same pair, never impute a cell."""
    value = r"([0-9][0-9,]*\.[0-9]{2})亿元"
    diff = r"(?:同比|比上年末?)(增加|减少)" + value + "," if amount else "同比"
    pattern = name + value + "," + diff + r"(增长|下降)([0-9]+\.[0-9]{2})%"
    matches = list(re.finditer(pattern, text))
    _require(len(matches) == 1, "missing_group_note")
    current, *delta, direction, change = matches[0].groups()
    _require(
        Decimal(current.replace(",", "")) * 100 == pair[0]
        and (Decimal(change) if direction == "增长" else -Decimal(change)) == _rate(*pair),
        "conflicting_group_note",
    )
    if amount:
        signed = Decimal(delta[1].replace(",", "")) * (100 if delta[0] == "增加" else -100)
        _require(signed == pair[0] - pair[1], "conflicting_group_change")


def _annual(main, label):
    return _profit_pair(_row(main, label), label, annual=True)


def _scope(text):
    _require(not re.search(
        r"境内机构|单体口径|母行|本行口径|非合并|母公司口径|不含子公司|本行单独|非集团"
        r"|港元|美元|外币|欧元|日元|币种:(?!人民币)", text,
    ), "ambiguous_profit_scope")


def _hxb_equity(rows, year, values, parent):
    """Use the equity movement as a check, never as a minority profit number."""
    header = (
        "3.3.3股东权益变动情况(单位:百万元)项目股本其他权益资本其他综盈余一般风未分配"
        "少数股股东权工具公积合收益公积险准备利润东权益益合计"
    )
    _require(_join(rows[:4]) == header, "wrong_equity_columns")
    vectors = []
    for r, label in zip(rows[4:8], (f"{year}年1月1日", "本期增加", "本期减少",
                                   f"{year}年12月31日"), strict=True):
        cells = r.text.split()
        _require("".join(cells[:-9]) == label, "wrong_equity_columns")
        amounts = tuple(Decimal(0) if x == "-" else _signed(x) for x in cells[-9:])
        _require(sum(amounts[:8]) == amounts[8], "inconsistent_equity")
        vectors.append(amounts)
    start, added, paid, end = vectors
    _require(
        all(start[i] + added[i] - paid[i] == end[i] for i in range(9))
        and added[6] == parent[0], "inconsistent_equity",
    )
    assets, debts, equity = values
    for i, vec in enumerate((end, start)):
        _require(
            assets[i] - debts[i] == vec[8] == equity[i] + vec[7] and vec[7] > 0,
            "inconsistent_equity",
        )


def _huaxia(rows, year):
    """Cross-check a direct parent amount and its signed change in section 3.1."""
    start = _one(rows, r"2\.2主要会计数据和财务指标")
    quarter = _one(rows, rf"2\.3{year}年分季度主要财务数据")
    results = _one(rows, r"3\.1经营业绩概况")
    profit = _one(rows, r"3\.2利润表分析")
    position = _one(rows, r"3\.3资产负债表分析")
    equity = _one(rows, r"3\.3\.3股东权益变动情况")
    annual, quarters = rows[start:quarter], rows[quarter:quarter + 7]
    description = _join(rows[results:profit])
    statement = rows[profit:position]
    balance = _join(rows[position:equity])
    data = _join(annual)
    _scope(data + description + _join(statement))
    change = (f"{year - 2}年(%)" if year == 2024 else f"(%){year - 2}年")
    _require(
        data.startswith(f"2.2主要会计数据和财务指标(单位:百万元)项目{year}年{year - 1}年"
                        f"本年比上年增减{change}主要会计数据")
        and f"项目{year}年末{year - 1}年末本年末比上年末" in data
        and "利息人民币" in data and "在计算基本每股收益及加权平均净资产收益率时" in data
        and "归属于上市公司普通股股东的净资产" in data
        and _join(quarters[1:3]) == "(单位:百万元)项目第一季度第二季度第三季度第四季度"
        and _join(statement[2:4]) == f"(单位:百万元)项目{year}年{year - 1}年增减额增幅(%)",
        "wrong_profit_columns",
    )
    parent = _annual(annual, _HXB)
    _quarters(quarters, _HXB, parent[0])
    net = _financials(annual, statement, both_changes=True)
    _require(
        _annual(annual, "营业收入") == _statement(statement, "营业收入", both_changes=True)
        and all(a != b for a, b in zip(net, parent, strict=True)), "conflicting_profit_tables",
    )
    heading = "3.1经营业绩概况"
    _require(
        description.startswith((heading + "报告期内,本集团", heading + f"{year}年,本集团"))
        and not re.search("本行|本公司", description.partition("实现" + _HXB)[0]),
        "unverified_parent_scope",
    )
    _match_note(description, "实现" + _HXB, parent, amount=True)
    _match_note(_join(statement), "报告期内,本集团净利润", net, amount=True)
    assets = _annual(annual, "资产总额")
    debts = _annual(annual, "负债总额")
    _match_note(description, "报告期末,本集团资产规模", assets, amount=True)
    _match_note(balance, "本集团资产总额", assets, amount=True)
    _match_note(balance, "本集团负债总额", debts, amount=True)
    _hxb_equity(rows[equity:equity + 8], year,
                (assets, debts, _annual(annual, "归属于上市公司股东的净资产")), parent)
    pages = {r.page for r in annual + quarters + rows[results:equity + 8]}
    return *parent, pages


def _ceb_header(main, year):
    # 2021 restates both comparatives. The 2022 footnote belongs to the third year.
    if year == 2021:
        expected = "项目2021年2020年2021年比20202019年(重述后)8年增减(%)(重述后)8"
        _require(
            "本集团发生同一控制下企业合并事项" in _join(main)
            and "本集团对比较报表的相关项目进行了追溯调整" in _join(main),
            "missing_restatement",
        )
    elif year == 2022:
        expected = "2022年比20212020年项目2022年2021年年增减(%)(重述后)"
    elif year == 2025:
        expected = "项目2025年2024年2025年比20242023年年增减(%)"
    else:
        expected = f"{year}年比{year - 1}项目{year}年{year - 1}年年增减(%){year - 2}年"
    _require(_join(main[1:4]) == expected + "经营业绩(人民币百万元)", "wrong_profit_columns")


def _ceb_position(rows, year, main):
    # Cross-foot assets, liabilities, owners and minority interests on the
    # same comparative basis. These are stocks, never minority income.
    dates = f"项目{year}年12月31日{year - 1}年12月31日" + ("(重述后)" if year == 2021 else "")
    asset, debt = _annual(main, "资产总额"), _annual(main, "负债总额")
    for label, pair in (("资产合计", asset), ("负债合计", debt)):
        r = _row(rows, label)
        cells = r.text.split()
        _require(
            "".join(cells[:-4]) == label and cells[-3::2] == ["100.00", "100.00"]
            and (_amount(cells[-4]), _amount(cells[-2])) == pair, "wrong_balance_sheet",
        )
    _require(_join(rows).count(dates) == 3, "wrong_balance_dates")
    i = _one(rows, "归属于本行股东权益合计[0-9,]+")
    _require("单位:人民币百万元" + dates in _join(rows[i - 11:i]), "wrong_equity_columns")
    pairs = []
    for r, name in zip(rows[i:i + 3], ("归属于本行股东权益合计", "少数股东权益", "股东权益合计"),
                       strict=True):
        fields = r.text.split()
        _require("".join(fields[:-2]) == name, "wrong_equity_columns")
        pairs.append((_amount(fields[-2]), _amount(fields[-1])))
    owners, minority, total = pairs
    _require(
        owners == _annual(main, "归属于本行股东的净资产")
        and total == _annual(main, "股东权益总额") and min(minority) > 0
        and all(asset[j] - debt[j] == total[j] == owners[j] + minority[j] for j in (0, 1)),
        "inconsistent_equity",
    )


def _ceb_results(main, statement, narrative):
    # Only an attribution immediately following the matched consolidated net
    # profit in BOTH tables can qualify as indirect same-statement evidence.
    net, parent = _two_tables(main, statement, _CEB)
    for rows in (main, statement):
        i = _one(rows, r"净利润[0-9].*")
        _require(
            i + 1 < len(rows) and rows[i + 1].compact.startswith(_CEB),
            "unlinked_attribution",
        )
    _require(
        "归属于本行普通股股东的净利润=归属于本行股东的净利润-本期宣告发放的优先股股息"
        in _join(main) and all(net[i] != parent[i] for i in (0, 1)),
        "unclear_parent_profit",
    )
    revenue = _annual(main, "营业收入")
    earned = ("利息净收入", "手续费及佣金净收入", "其他收入")
    spent = ("业务及管理费", "税金及附加", "信用资产减值损失", "其他资产减值损失", "其他支出")
    parts = [_statement(statement, label) for label in earned]
    costs = [_statement(statement, label) for label in spent]
    outside = _statement(statement, "营业外收支净额")
    before = _annual(main, "利润总额")
    _require(
        _financials(main, statement) == net
        and all(
            sum(p[i] for p in parts) == revenue[i]
            and revenue[i] - sum(p[i] for p in costs) + outside[i] == before[i]
            for i in (0, 1)
        ),
        "conflicting_revenue",
    )
    _require(
        not re.search(r"本行|单体|本公司|母公司|非集团|境内分行", narrative)
        and "本集团" in narrative.partition("实现净利润")[0],
        "unverified_group_profit",
    )
    _match_note(narrative, "本集团(?:实现)?营业收入", revenue, amount=False)
    _match_note(narrative, "实现净利润", net, amount=False)
    return parent


def _ceb_cash(main, quarters, rows):
    """One more group anchor for the annual table. Cash flow is not an investment test."""
    label = "经营活动产生的现金流量净额"
    amounts = []
    for block in (main, quarters):
        fields = block[_one(block, label + ".*")].text.split()
        _require("".join(fields[:-4]) == label, "wrong_cash_columns")
        amounts.append(fields[-4:])
    anchor = rows[_one(rows, r"本集团经营活动产生的现金净流[入出].*")]
    match = re.match(r"本集团经营活动产生的现金净流([入出])([0-9,]+\.[0-9]{2})亿元", anchor.compact)
    _require(match, "missing_cash_note")
    cash = Decimal(match[2].replace(",", "")) * (100 if match[1] == "入" else -100)
    _require(
        _signed(amounts[0][0]) == cash == sum(map(_signed, amounts[1])),
        "inconsistent_cash",
    )
    return anchor.page


def _everbright(rows, year):
    lines = [r for r in rows if r.compact != str(r.page)]
    _require("“本集团”指中国光大银行股份有限公司及其附属子公司。" in _join(lines[:45]),
             "missing_group_definition")
    start = _one(lines, r"4\.1(?:近三年主要会计数据和财务指标|主要财务数据及指标)")
    quarterly = _one(lines, r"4\.2(?:报告期分季度的主要会计数据|本年度分季度经营指标)")
    begin = _one(lines, r"1\.2营(?:业收入|收结构).*")
    end = _one(lines, r"1\.3.*")
    income = _one(lines, r"2[、.]利润表主要项目")
    balance = _one(lines, r"3[、.]资产负债表主要项目")
    last = _one(lines, r"股东权益合计[0-9,]+") + 1
    _require(start < quarterly < begin < end < income < balance < last, "wrong_section_order")
    main = lines[start:quarterly]
    statement = lines[income:balance]
    quarters = lines[quarterly:quarterly + 8]
    _scope(_join(main + statement + quarters))
    _ceb_header(main, year)
    marker = "(重述后)" if year == 2021 else ""
    _require(
        _join(statement[1:3]) == f"单位:人民币百万元项目{year}年{year - 1}年{marker}增减额"
        and _join(quarters[1:]).startswith("单位:人民币百万元项目一季度二季度三季度四季度"
                                           + marker * 3 + "营业收入"),
        "wrong_profit_columns",
    )
    parent = _ceb_results(main, statement, _join(lines[begin:end]))
    _quarters(quarters, _CEB, parent[0])
    _ceb_position(lines[balance:last], year, main)
    pages = {r.page for r in main + quarters + lines[begin:end] + lines[income:last]}
    pages.add(_ceb_cash(main, quarters, lines[last:]))
    pages.update(r.page for r in lines[:45] if "本集团" in r.compact or r.compact == "司。")
    return *parent, pages


def _with_profit(original, current, prior, pages):
    """Preserve the two source ratios, their original proofs, and all scope flags."""
    _require(
        original.basis == "group" and original.parent_holder_net_profit is None
        and original.prior_parent_holder_net_profit is None,
        "unexpected_frozen_evidence",
    )
    proof = tuple(sorted(set(pages)))
    _require(proof and min(proof) > 0, "missing_profit_proof")
    return replace(
        original, parent_holder_net_profit=current * 1_000_000,
        prior_parent_holder_net_profit=prior * 1_000_000,
        pagenos={
            **original.pagenos, "parent_holder_net_profit": proof,
            "prior_parent_holder_net_profit": proof,
        },
    )


def verify(body: bytes, symbol: str, year: int) -> summary.BankReport:
    """Check only the designated version. A missing comparison fails the audit.

    The caller must separately verify receipt, issuer disclosure date and any
    later correction. The result confers no point-in-time eligibility.
    """
    digest = _version(symbol, year)
    _require(type(body) is bytes and 0 < len(body) <= summary.MAX_BYTES, "invalid_pdf")
    _require(sha256(body).hexdigest() == digest, "unverified_version")
    with localcontext() as ctx:
        ctx.prec = 64
        rows = summary._read(body)
        original = summary._parse(rows, symbol, year)
        kind = attribution(symbol, year)
        reader = _everbright if kind == "same_statement" else _huaxia
        return _with_profit(original, *reader(rows, year))
