"""Offline bank summary layouts. All numbers and issuer names are synthetic."""

from dataclasses import FrozenInstanceError
from decimal import Decimal as D
from io import BytesIO
from types import SimpleNamespace

import pytest
from pypdf import PdfWriter

from app.data_sources import bank_annual_text as bank
from app.data_sources.annual_report_text import ReportError

BODY = b"%PDF-1.7\n%%EOF"
COVER = """测试商业银行股份有限公司 2024 年年度报告摘要
证券代码：002001    证券简称：测试银行
优先股代码：140003
一、重要提示
本年度报告摘要所载财务数据和指标按照中国企业会计准则编制，除特别说明外，为本公司合并数据。
"""
PROFIT = """近三年主要会计数据和财务指标
项目     2024年      2023年   本年比上年    2022年
经营业绩（人民币 千元）                变动率（%）
净利润 900 820 9.76 690
归属于母公司股东的净利润 120.50 100 20.50 70
扣除非经常性损益后归属于母公司股东的净利润 105 100 5.00 70
"""
QUALITY = """项目 2024 年    2023 年    本年末比     2022 年
     12 月 31 日 12 月 31 日 上年末    12 月 31 日
资产质量指标（%）               变动
不良贷款率       1.15     1.25       (0.10)    1.29
拨备覆盖率       211.35   201.23       10.12    197.80
拨贷比           2.44     2.52       (0.08)    2.55
"""
REGULATORY = """监管指标 监管标准   2024年12月31日 2023年12月31日 2022年12月31日
资本充足率（%）    ≥10.5   13.20    12.75  12.15
不良贷款比率（%）  ≤5       1.15     1.25    1.29
拨备覆盖率（%）    ≥150     211.35   201.23  197.80
贷款拨备率（%）    不适用    2.44     2.52   2.55
"""
NO_DEFAULT = COVER.partition("本年度报告摘要所载")[0]
WITNESS = (
    "报告期末，按五级分类口径统计，本集团后三类不良贷款余额为68亿元，"
    "不良贷款率1.15%，较上年末下降0.10个百分点；不良贷款的准备金覆盖率"
    "达211.35%，比上年末上升10.12个百分点。\n"
)
SOLO_TABLE = (
    "监管指标 监管标准 2024年末 2023年末 2022年末\n"
    "拨备覆盖率 ≥130 213.12 201.31 190.21\n贷款拨备率 ≥1.8 2.49 2.48 2.12\n"
    "注：(1)本表中资本充足率、资产流动性比率、单一最大客户贷款比例、最大十家客户贷款比例、"
    "拨备覆盖率、贷款拨备率按照上报监管机构数据计算，数据口径为母公司口径。"
)


@pytest.fixture
def parse(monkeypatch):
    class Page:
        def __init__(self, text):
            self.text = text

        def extract_text(self, **kwargs):
            assert kwargs["extraction_mode"] == "layout"
            return self.text

        def get_contents(self):
            return None

    def run(quality=QUALITY, profit=PROFIT, cover=COVER, symbol="002001.SZ", year=2024):
        pages = [Page(cover), Page(""), Page(profit), Page(quality)]
        pdf = SimpleNamespace(is_encrypted=False, pages=pages)
        monkeypatch.setattr(bank, "PdfReader", lambda _: pdf)
        return bank.parse(BODY, symbol, year)

    return run


@pytest.mark.parametrize("quality", [QUALITY, REGULATORY])
def test_comparable_group_ratios_and_cny_profit_with_physical_pages(parse, quality):
    r = parse(quality)
    assert r.basis == "group"
    assert (r.npl_ratio, r.prior_npl_ratio) == (D("1.15"), D("1.25"))
    assert (r.provision_coverage, r.prior_provision_coverage) == (D("211.35"), D("201.23"))
    assert (r.parent_holder_net_profit, r.prior_parent_holder_net_profit) == (120500, 100000)
    assert r.pagenos["parent_holder_net_profit"] == (3,)
    assert r.pagenos["prior_npl_ratio"] == (4,)
    assert r.pagenos["provision_coverage"] == (4,)
    with pytest.raises(FrozenInstanceError):
        r.npl_ratio = D("1.10")


def test_consistent_duplicate_ratios_and_stock_profile_on_cover(parse):
    cover = COVER.replace("证券代码：002001", "A股 上海证券交易所 测试银行 600001")
    r = parse(QUALITY + REGULATORY, cover=cover, symbol="600001.SH")
    assert r.npl_ratio == D("1.15") and r.parent_holder_net_profit == D("120500")


def test_chinese_fiscal_year_and_ordinary_share_profile_require_explicit_header(parse):
    heading = "股票种类 股票上市交易所 股票简称 股票代码 变更前股票简称"
    cover = COVER.replace("2024 年年度报告摘要", "二〇二四年度报告摘要")
    cover = cover.replace("证券代码：002001", heading + "\n普通股 A 股 测试银行 002001 -")
    assert parse(cover=cover).year == 2024
    for invalid in (cover.replace("二〇二四", "二〇二三"), cover.replace(heading, "")):
        with pytest.raises(ReportError):
            parse(cover=invalid)


def test_explicit_change_in_percentage_points_parsed_with_direction(parse):
    text = QUALITY.replace("(0.10)", "下降 0.10 个百分点").replace("10.12", "上升 10.12 个百分点")
    assert parse(quality=text).prior_npl_ratio == D("1.25")
    with pytest.raises(ReportError):
        parse(quality=text.replace("下降", "上升"))


def test_same_filing_dual_reconciliation_and_separate_parent_table(parse):
    # The group paragraph is on physical page one. Neither the narrative nor
    # the second (bank-only) table may substitute a missing annual comparison.
    q = QUALITY.replace("拨备覆盖率", "贷款减值准备对不良贷款比率") + SOLO_TABLE
    result = parse(cover=NO_DEFAULT + WITNESS, quality=q)
    assert result.provision_coverage == D("211.35")
    assert result.prior_provision_coverage == D("201.23")
    assert result.pagenos["npl_ratio"] == result.pagenos["provision_coverage"] == (1, 4)
    assert result.prior_parent_holder_net_profit == D("100000")
    for bad in (
        q.replace("母公司口径", "合并口径"), q.replace("贷款减值准备对不良贷款比率", "拨贷比"),
        q.replace("1.25", "1.24").replace("0.10", "0.09"), "个人贷款\n" + q,
    ):
        with pytest.raises(ReportError):
            parse(cover=NO_DEFAULT + WITNESS, quality=bad)


@pytest.mark.parametrize("bad", [
    WITNESS.replace("上升", "下降"), WITNESS.replace("本集团", "本行"),
    WITNESS.replace("报告期末", "上年报告期末"), WITNESS.replace("报告期末", "2023年报告期末"),
    WITNESS.replace("本集团", "本集团个人"), WITNESS.replace("10.12个百分点", "10.12%"),
    WITNESS.replace("10.12个百分点", "10.11个百分点"), WITNESS.split("；")[0],
    WITNESS + WITNESS.replace("1.15", "1.16"),
])
def test_same_group_both_values_and_both_comparisons_are_mandatory(parse, bad):
    with pytest.raises(ReportError):
        parse(cover=NO_DEFAULT + bad)


@pytest.mark.parametrize("comparison", ["同比增加20.50亿元", "比上年增长20.50%"])
def test_bank_shareholders_need_annual_group_profit_evidence(parse, comparison):
    profit = PROFIT.replace("人民币 千元", "人民币 百万元").replace("母公司股东", "本行股东")
    profit = profit.replace("120.50 100 20.50 70", "12050 10000 20.50 7000")
    p = f"报告期内，本集团实现归属于本行股东的净利润120.50亿元，{comparison}。"
    cover = NO_DEFAULT + WITNESS + p
    item = parse(cover=cover, profit=profit)
    assert item.parent_holder_net_profit == 12050000000
    assert item.prior_parent_holder_net_profit == 10000000000
    assert item.pagenos["parent_holder_net_profit"] == (1, 3)
    for bad in (
        NO_DEFAULT + WITNESS, cover.replace("120.50亿元", "120.51亿元"),
        cover.replace("20.50", "21.50"), cover.replace("本行股东", "本行普通股股东"),
        cover.replace("本集团实现", "本行实现"),
    ):
        missing = parse(cover=bad, profit=profit)
        assert missing.npl_ratio == D("1.15") and missing.parent_holder_net_profit is None


def test_same_annual_profit_may_repeat_with_amount_and_rate_columns(parse):
    repeat = """单位：人民币千元
项目 2024 年 2023 年 增(减)额 变动(%)
归属于母公司股东的净利润 120.50 100 20.50 20.50
"""
    assert parse(profit=PROFIT + repeat).parent_holder_net_profit == 120500
    for invalid in (
        repeat.replace("120.50", "120.51"), repeat.replace("千元", "万元"),
        repeat.replace("100 20.50", "100 20.21"), repeat.replace("20.50\n", "-20.50\n"),
    ):
        assert parse(profit=PROFIT + invalid).parent_holder_net_profit is None


@pytest.mark.parametrize("ratios", ["", WITNESS])
def test_profit_paragraphs_are_independent_cross_checks_even_without_ratio_paragraph(parse, ratios):
    profit = PROFIT.replace("人民币 千元", "人民币 百万元")
    a = "报告期内，本集团实现归属于本行股东的净利润1.205亿元，同比增长20.50%。\n"
    b = "报告期内，本集团实现归属于本行股东的净利润0.99亿元，同比下降1.00%。\n"
    for text in (b, a + b, b + a, a + b + a, a + a.replace("20.50%", "20.51%")):
        report = parse(cover=COVER + ratios + text, profit=profit)
        assert report.parent_holder_net_profit is report.prior_parent_holder_net_profit is None
        assert report.npl_ratio == D("1.15") and report.provision_coverage == D("211.35")
        assert "parent_holder_net_profit" not in report.pagenos
        assert report.pagenos["conflicting_parent_holder_net_profit"] == (1, 3)

    report = parse(cover=COVER + ratios + a + a.replace("20.50%", "0.205亿元"), profit=profit)
    assert report.parent_holder_net_profit == 120500000
    assert report.pagenos["parent_holder_net_profit"] == (1, 3)
    with pytest.raises(ReportError, match="unverified_group"):
        parse(cover=NO_DEFAULT + a, profit=profit)


def _balance_fixture():
    date = "2024年12月31日 2023年12月31日"
    title = f"人民币百万元,百分比除外\n项目 {date}\n金额 占比(%) 金额 占比(%)"
    return f"""{date} 2022年12月31日
报告期末数据(人民币百万元)
资产总额 2,000 1,800 1,500
发放贷款和垫款总额 1,050 825 800
贷款减值准备 50 48 39
发放贷款和垫款净额 1000 777 761
负债总额 1500 1380 1200
归属于母公司股东的权益 480 400 290
{date} 2022年12月31日
资产质量(%)
不良贷款率 8 2.00 3.00 3.40
拨备覆盖率 9 250.00 200.00 190.00
贷款拨备率 10 5.00 6.00 6.46
8、不良贷款余额(不含应计利息)除以发放贷款和垫款总额(不含应计利息)。
9、贷款减值准备余额(不含应计利息)除以不良贷款余额(不含应计利息),
其中贷款减值准备余额(不含应计利息)不包括核算至其他综合收益项下的票据与福费廷的减值准备余额。
10、贷款减值准备余额(不含应计利息)除以发放贷款和垫款总额(不含应计利息),
其中贷款减值准备余额(不含应计利息)不包括核算至其他综合收益项下的票据与福费廷的减值准备余额。
资产主要项目
{title}
发放贷款和垫款总额 1,050 - 825 -
减:贷款减值准备 50 - 48 -
发放贷款和垫款净额 1000 50.0 777 43.2
金融投资 500 25.0 540 30.0
现金及存放中央银行款项 250 12.5 180 10.0
存放同业和拆出资金 100 5.0 90 5.0
买入返售金融资产 120 6.0 180 10.0
其他 30 1.5 33 1.8
资产合计 2000 100 1800 100
负债主要项目
{title}
负债合计 1500 100 1380 100
下表列示了于所示日期股东权益构成情况。
{title}
少数股东权益 20 4.0 20 4.8
股东权益合计 500 100 420 100
贷款五级分类分布情况
{title}
正常 950 95.00 736 92.00
关注 30 3.00 40 5.00
不良贷款 20 2.00 24 3.00
次级 10 1.00 12 1.50
可疑 5 0.50 8 1.00
损失 5 0.50 4 0.50
小计 1000 100 800 100
应计利息 50 - 25 -
合计 1050 - 825 -
"""


def test_balance_sheet_bridge_verifies_printed_pairs_without_filling_gaps(parse):
    data = _balance_fixture()
    report = parse(quality=data, cover=NO_DEFAULT)
    assert (report.npl_ratio, report.prior_npl_ratio) == (D("2.00"), D("3.00"))
    assert (report.provision_coverage, report.prior_provision_coverage) == (250, 200)
    assert report.parent_holder_net_profit == 120500
    for old, new in [
        ("不包括核算", "包括核算"), ("股东权益合计 500", "股东权益合计 501"),
        ("少数股东权益 20", "少数股东权益 10"), ("资产合计 2000", "资产合计 2200"),
        ("负债合计 1500", "负债合计 1501"), ("净额 1000", "净额 1001"),
        ("金融投资 500", "金融投资 501"),
        ("利息 50 - 25", "利息 50 - 24"), ("损失 5", "损失 6"),
        ("小计 1000", "小计 1001"), ("贷款 20 2.00", "贷款 20 2.01"),
        ("250.00", "250.01"), ("200.00", "-"), ("5.00 6.00", "5.00 6.01"),
        ("项目 2024年12月31日", "项目 2024年9月30日"),
        ("2023年12月31日 2022年", "2022年12月31日 2023年"),
    ]:
        assert old in data
        with pytest.raises(ReportError):
            parse(quality=data.replace(old, new), cover=NO_DEFAULT)


def test_bare_years_group_default_and_separate_footnote_before_label(parse):
    cover = COVER.replace("本公司合并数据", "本行及本行所属子公司合并数据")
    quality = """2024 2023 比上年变动 2022
变动百分点
资产质量指标(%)
不良贷款率(7) 1.15 1.25 (0.10) 1.29
(8) 211.35 201.23 10.12 197.80
拨备覆盖率
(7)不良贷款余额除以客户贷款总额。
(8)贷款减值准备余额除以不良贷款余额。
"""
    assert parse(quality=quality, cover=cover).provision_coverage == D("211.35")
    with pytest.raises(ReportError):
        parse(quality=quality.replace("除以不良贷款余额", "除以贷款总额"), cover=cover)


def test_explicit_group_section_and_restated_prior_require_date_alignment(parse):
    quality = """主要财务指标(%) 2024年    2023年     变化     2023年    2022年
                        (经重述)  (百分点)  (重述前)
不良贷款率 1.15 1.25 (0.10) 1.22 1.29
拨备覆盖率 211.35 201.23 10.12 203.23 197.80
"""
    profit = "报告期末，本集团按照中国会计准则编制的主要会计数据和财务\n指标如下：\n" + PROFIT
    item = parse(quality=quality, cover=NO_DEFAULT, profit=profit)
    assert item.prior_npl_ratio == D("1.25") and item.prior_provision_coverage == D("201.23")
    for bad in (quality.replace("经重述", "重述前"), quality.replace("2023年", "2022年"),
                quality.replace("1.25", "1.20")):
        with pytest.raises(ReportError):
            parse(quality=bad, cover=NO_DEFAULT, profit=profit)

def test_annual_adjustment_requires_clear_after_column_and_comparison(parse):
    profit = """单位：人民币千元
                       2023 年               本期比上年同
项目    2024 年                             期增减(%)         2022 年
                调整前        调整后            调整后
归属于母公司股东的净利润 120 90 100 20 80"""
    r = parse(profit=profit)
    assert r.parent_holder_net_profit == 120000 and r.prior_parent_holder_net_profit == 100000
    for bad in (profit.replace("调整前", "调整后"), profit.replace("90 100", "100 90"),
                profit.replace("2023 年", "2022 年"), profit.replace("期增减", "季度增减")):
        item = parse(profit=bad)
        assert item.parent_holder_net_profit is item.prior_parent_holder_net_profit is None


def test_separate_migration_note_and_unrelated_preferred_share_code(parse):
    text = REGULATORY.replace("监管指标 监管标准", "指标 监管指标")
    text += "注：以上不良贷款率、拨备覆盖率采用合并口径。贷款迁徙率为母公司口径。"
    cover = COVER.replace("优先股代码：140003", "优先股 股票代码：360008")
    assert parse(quality=text, cover=cover).provision_coverage == D("211.35")
    with pytest.raises(ReportError, match="bank_only_or_mixed"):
        parse(quality=text.replace("贷款迁徙率", "不良贷款率、贷款迁徙率"))


def test_marked_footnote_never_becomes_coverage_ratio(parse):
    text = QUALITY.replace("拨备覆盖率       ", "拨备覆盖率 7\n       ") + "7.本指标说明。"
    item = parse(text)
    assert item.provision_coverage == D("211.35")
    with pytest.raises(ReportError):
        parse(text.replace("7.本指标", "6.本指标"))


@pytest.mark.parametrize("old,new", [
    ("002001", "002002"), ("一、重要提示", "股票代码：002002\n一、重要提示"),
    ("002001", "002001、002002"),
    ("2024 年", "2023 年"), ("年度报告摘要", "年度报告全文"),
    ("年度报告摘要", "年度报告摘要（更正后）"), ("年度报告摘要", "年度报告摘要（修订版）"),
    ("测试商业银行", "测试保险"), ("测试商业银行", "关于子公司测试商业银行"),
    ("测试商业银行", "另一家银行股份有限公司\n测试商业银行"),
    ("本公司合并数据", "本行单体数据"), ("本公司合并数据", "公司披露数据"),
    ("为本公司合并数据", "资本充足率为本集团口径"),
    ("为本公司合并数据", "不再采用本集团口径"),
])
def test_issuer_year_scope_and_revision_are_mandatory(parse, old, new):
    with pytest.raises(ReportError):
        parse(cover=COVER.replace(old, new))


@pytest.mark.parametrize("title", [
    "测试商业银行股份有限公司2024年年度报告摘要\n（修订版）",
    "其他银行股份有限公司2024年年度报告摘要",
    "其他银行股份有限公司\n2024年\n年度报告摘要",
    "其他银行股份\n有限公司2024年年度报告摘要",
    "（更正稿）\n2024年年度报告摘要", "2024年年度报告摘要\n2025年3月修订版",
    "2024年\n年度报告摘要（更正稿）", "2023年\n年度报告摘要",
    "二〇二四年\n年度报告\n摘要\n（勘误）",
])
def test_repeated_headers_must_identify_the_same_original_issuer_and_year(parse, title):
    with pytest.raises(ReportError, match="conflicting_title|wrong_issuer"):
        parse(profit=title + "\n" + PROFIT)


def test_split_original_title_and_unrelated_text_are_not_a_correction(parse):
    header = "测试商业银行股份有限公司\n二〇二四年\n年度报告摘要\n"
    report = parse(profit=header + PROFIT,
                   quality=header + "补充财务比率\n" + QUALITY + "公司本年已修订内部章程。")
    assert report.parent_holder_net_profit == 120500


def test_page_break_with_cited_rule_is_not_a_revision_of_the_bank_filing(parse):
    start = "2024年度报告摘要\n(2010年修订)要求计算。\n"
    note = ("按照证监会《公开发行证券的公司信息披露编报规则第9号"
            "——净资产收益率和每股收益的计算及披露》\n3\n")
    assert parse(profit=PROFIT+note, quality=start+QUALITY).npl_ratio == D("1.15")
    with pytest.raises(ReportError):
        parse(quality=start+QUALITY)


@pytest.mark.parametrize("row", [
    "扣除非经常性损益后的加权平均10.69 10.23 0.46 11.10\n1,3\n净资产收益率",
    "扣除非经常性损益后的加权平均净资14.87 14.73 上升0.14个百分点 14.27\n产收益率",
])
def test_weighted_average_in_unrelated_return_is_not_a_ratio_period(parse, row):
    quality = QUALITY.replace("不良贷款率", row + "\n不良贷款率")
    assert parse(quality=quality).provision_coverage == D("211.35")
    with pytest.raises(ReportError, match="not_year_end"):
        parse(quality=quality.replace("不良贷款率", "全年平均\n不良贷款率"))


def test_later_business_analysis_does_not_qualify_unrelated_group_ratios(parse):
    note = "业务回顾。本行消费贷款（不含按揭贷款）总额1,064.44亿元。"
    assert parse(quality=QUALITY + "其他内容\n" * 20 + note).npl_ratio == D("1.15")
    with pytest.raises(ReportError, match="partial_portfolio"):
        parse(quality=QUALITY + "其他内容\n" * 20 + note + "\n上述两项指标仅包含对公贷款。")


@pytest.mark.parametrize("scope", [
    "非合并口径", "母行非合并数据", "本行口径，仅资本充足率为本集团口径",
    "仅资本充足率为本集团口径", "母行口径，以下监管指标为本集团口径",
])
def test_negative_default_or_limited_exception_cannot_become_group(parse, scope):
    cover = COVER.replace("本公司合并数据", scope) + "二、公司介绍\n(一)公司概况"
    with pytest.raises(ReportError):
        parse(cover=cover)
    with pytest.raises(ReportError):
        parse(cover=cover, quality="本集团口径\n" + QUALITY)


def test_positive_default_survives_intervening_pages_but_not_a_local_override(parse):
    cover = COVER + "二、公司介绍\n(一)公司概况"
    assert parse(cover=cover).basis == "group"
    with pytest.raises(ReportError, match="bank_only"):
        parse(cover=cover, profit=PROFIT + "以下为非合并口径\n科目\n附表\n表头\n")


@pytest.mark.parametrize("statement", [
    "不采用本集团口径", "并非为本公司合并数据", "不按照合并口径",
    "不良贷款率及拨备覆盖率均以母公司数据列示", "不良贷款率和拨备覆盖率均为本行口径",
    "不良贷款率及拨备覆盖率不包含子公司", "不良贷款率与拨备覆盖率采用并表前口径",
])
def test_reject_negated_declarations_and_late_metric_exceptions(parse, statement):
    with pytest.raises(ReportError):
        parse(cover=COVER.replace("为本公司合并数据", statement))
    with pytest.raises(ReportError):
        parse(quality=QUALITY + "非关键说明\n" * 28 + "附注：" + statement + "。")


def test_no_rounding_tolerance_for_opposite_sign_or_segment_label(parse):
    with pytest.raises(ReportError, match="inconsistent_change"):
        parse(quality=QUALITY.replace("1.15", "1.24").replace("(0.10)", "0.01"))
    with pytest.raises(ReportError, match="partial_portfolio"):
        parse(quality=QUALITY.replace("不良贷款率", "个人经营性贷款\n不良贷款率"))
    with pytest.raises(ReportError, match="partial_portfolio"):
        parse(quality="个人贷款\n" + QUALITY)


@pytest.mark.parametrize("quality", [
    "母公司财务报表\n" + QUALITY, "母公司\n财务报表\n" + QUALITY,
    "母公司财务报表（续）\n" + QUALITY, "个人客户信贷资产质量指标\n" + QUALITY,
    QUALITY.replace("资产质量指标（%）", "信用卡贷款资产质量指标（%）"),
    QUALITY.replace("资产质量指标（%）", "个人住房贷款资产质量指标（%）"),
    QUALITY + "（上述两项指标仅包含对公贷款）",
    QUALITY + "（仅包含对公贷款）", QUALITY + "（上述指标未包括个人贷款）",
    QUALITY + "附注：不良贷款率及拨备覆盖率仅统计个人贷款。",
    QUALITY + "（以上指标仅包含\n信用卡贷款）",
])
def test_parent_financial_statements_or_segment_scopes_override_group(parse, quality):
    with pytest.raises(ReportError, match="partial_portfolio|bank_only_or_mixed"):
        parse(cover=COVER + WITNESS, quality=quality)


def test_unrelated_customer_statistics_do_not_limit_the_loan_table(parse):
    r = parse(quality=QUALITY + "注：客户数仅包含个人客户。\n信用卡贷款余额为10亿元。")
    assert r.npl_ratio == D("1.15")


@pytest.mark.parametrize("limited", [
    "个人贷款资产质量分析\n" + QUALITY,
    QUALITY + "（以上不良贷款率及拨备覆盖率不含境外分行）\n",
    QUALITY.replace("资产质量指标（%）", "资产质量指标（%）\n以下为外币贷款"),
])
def test_headings_and_footnotes_must_not_restrict_the_loan_population(parse, limited):
    with pytest.raises(ReportError, match="partial_portfolio"):
        parse(quality=limited)


def test_explicit_revision_after_important_notice_invalidates_bank_cover(parse):
    cover = COVER.replace("一、重要提示", "一、重要提示\n本公告为修订后的年度报告摘要")
    with pytest.raises(ReportError, match="revised_or_indirect"):
        parse(cover=cover)


def test_restated_stock_columns_cannot_supply_a_profit_flow(parse):
    profit = """报告期末数据(人民币千元) 2024年末   2023年末     变化     2023年末    2022年
                        (经重述)  (%)  (重述前)
归属于母公司股东的净利润 120 100 20 110 95
"""
    report = parse(profit=profit)
    assert report.parent_holder_net_profit is report.prior_parent_holder_net_profit is None
    assert report.npl_ratio == D("1.15")


@pytest.mark.parametrize("period", ["全年平均", "年初", "年中", "全年加权平均", "年均"])
def test_non_year_end_columns_override_generic_asset_quality_heading(parse, period):
    with pytest.raises(ReportError, match="not_year_end"):
        parse(quality=QUALITY.replace("12 月 31 日", period))
    with pytest.raises(ReportError, match="not_year_end"):
        parse(quality=period + "\n" + QUALITY)
    restated = """主要财务指标(%) 2024年    2023年     变化     2023年    2022年
                        (经重述)  (百分点)  (重述前)
不良贷款率 1.15 1.25 (0.10) 1.22 1.29
拨备覆盖率 211.35 201.23 10.12 203.23 197.80
"""
    with pytest.raises(ReportError, match="not_year_end"):
        parse(quality=restated.replace("2024年", "2024年" + period))
    adjusted = """                       2023 年               本期比上年同
项目    2024 年末                           期增减(百分点)         2022 年末
                调整前        调整后            调整后
不良贷款率(%) 1.15 1.22 1.25 (0.10) 1.29
拨备覆盖率(%) 211.35 203.23 201.23 10.12 197.80
"""
    assert parse(quality=adjusted).prior_npl_ratio == D("1.25")
    with pytest.raises(ReportError, match="not_year_end"):
        parse(quality=adjusted.replace("2024 年末", "2024 年" + period))


@pytest.mark.parametrize("old,new", [
    ("2023 年", "2021 年"), ("2024 年", "2023 年"),
    ("12 月 31 日", "6 月 30 日"), ("2023 年", "2023 年（调整前）"),
    ("2023 年", "2023 年（调整后）"), ("2023 年", "2023 年（经重述）"),
    ("1.15", "11.5"), ("(0.10)", "0.10"), ("10.12", "10.21"),
    ("1.15", "1,15"), ("1.15", "1.15 5"), ("1.25", "—"),
    ("211.35", "(211.35)"), ("资产质量指标（%）", "资产质量指标"),
    ("拨备覆盖率", "拨贷比"), ("拨备覆盖率", "贷款拨备率"),
    ("不良贷款率", "公司贷款不良贷款率"), ("不良贷款率", "逾期贷款率"),
])
def test_invalid_ratio_tables_never_supply_partial_or_shifted_values(parse, old, new):
    with pytest.raises(ReportError):
        parse(QUALITY.replace(old, new))


def test_do_not_confuse_regulatory_target_bank_only_or_conflicting_tables(parse):
    for t in (
        REGULATORY.replace("≥150", "150"), REGULATORY.replace("监管标准", ""),
        REGULATORY + "注：除资本充足率为本集团口径外，其他指标均为本行口径。",
        REGULATORY + "注：上述数据为母行口径。",
        REGULATORY.replace("监管指标", "监管指标 本集团 本行"),
        QUALITY + REGULATORY.replace("211.35", "220.15"),
    ):
        with pytest.raises(ReportError):
            parse(t)


@pytest.mark.parametrize("profit", [
    "", PROFIT.replace("母公司股东", "母公司普通股股东"),
    PROFIT.replace("母公司股东", "母公司少数股东"),
    PROFIT.replace("人民币 千元", "美元 千元"), PROFIT.replace("人民币 千元", "千元"),
    PROFIT.replace("20.50 70", "-20.50 70"), PROFIT.replace("100 20.50", "- 20.50"),
    PROFIT + PROFIT.replace("120.50", "130.00").replace("20.50 70", "30.00 70"),
    PROFIT + PROFIT.replace("120.50", "130.00"),
])
def test_ambiguous_profit_stays_missing_without_losing_verified_ratios(parse, profit):
    r = parse(profit=profit)
    assert r.npl_ratio == D("1.15")
    assert r.parent_holder_net_profit is r.prior_parent_holder_net_profit is None
    assert "parent_holder_net_profit" not in r.pagenos


@pytest.mark.parametrize("before,after", [
    ("扣除非经常性损益后的\n", ""), ("扣非后的\n", ""),
    ("扣除非经常性损益\n后的\n", ""), ("", "\n（扣除优先股股息后）"),
    ("", "\n（扣除非经常性损益后）"), ("", "\n（扣除永续债利息后）"),
])
def test_split_profit_modifiers_never_count_as_total_parent_profit(parse, before, after):
    line = "归属于母公司股东的净利润 120.50 100 20.50 70"
    profit = PROFIT.replace(line, before + line + after)
    report = parse(profit=profit)
    assert report.parent_holder_net_profit is report.prior_parent_holder_net_profit is None
    assert report.npl_ratio == D("1.15") and report.provision_coverage == D("211.35")


def test_separate_adjusted_profit_row_does_not_invalidate_original(parse):
    profit = PROFIT.replace("损益后归属于", "损益后的\n归属于")
    report = parse(profit=profit)
    assert report.parent_holder_net_profit == 120500


def test_own_document_and_input_limits_are_enforced(parse, monkeypatch):
    for args in ({"symbol": "600000.SZ"}, {"year": 2026}, {"year": 2024.0}):
        with pytest.raises(ReportError, match="invalid_scope"):
            parse(**args)
    for data in (b"html", b"%PDF-1.7", BODY + b"a" * bank.MAX_BYTES):
        with pytest.raises(ReportError, match="invalid_pdf"):
            bank.parse(data, "002001.SZ", 2024)
    pdf = SimpleNamespace(is_encrypted=False, pages=[None] * 121)
    monkeypatch.setattr(bank, "PdfReader", lambda _: pdf)
    with pytest.raises(ReportError, match="page_limit"):
        bank.parse(BODY, "002001.SZ", 2024)


def test_encrypted_and_blank_pdfs_are_rejected_by_real_reader():
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    for encrypted in (False, True):
        if encrypted:
            writer.encrypt("test")
        data = BytesIO()
        writer.write(data)
        with pytest.raises(ReportError, match="encrypted_pdf" if encrypted else "wrong_report"):
            bank.parse(data.getvalue(), "002001.SZ", 2024)
