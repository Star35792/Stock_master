"""Synthetic annual disclosures; no database, external provider or backtest inputs."""

from datetime import date
from decimal import Decimal as D, Inexact, localcontext

import pytest

from app.data_sources import annual_group_summary as group
from app.data_sources.annual_report_text import MAX_PAGES, MAX_TEXT, Report, ReportError


@pytest.mark.parametrize(
    ("symbol", "year"),
    [
        ("600000.SH", 2023), ("601088.SZ", 2023), ("000063.SH", 2023),
        ("600332.SH", 2021), ("600938.SH", 2022), ("000063.SZ", 2022),
        ("601857.SH", 2019), ("600028.SH", 2026), ("601088.SH", 2019),
        ("601088.SH", 2020.0), ("601088.SH", True), (None, 2023), ([], 2023),
    ],
)
def test_only_reviewed_issuer_years(symbol, year):
    assert group.supports(symbol, year) is False
    with pytest.raises(ReportError, match="invalid_scope"):
        group.parse("年报", symbol, year)


@pytest.mark.parametrize(
    "text", [None, b"pdf", "", "\f\n", "\ud800", "正文" + "\f" * MAX_PAGES + "末页"],
)
def test_reject_invalid_text(text):
    with pytest.raises(ReportError):
        group.parse(text, "600938.SH", 2023)


def test_multibyte_extraction_limit():
    with pytest.raises(ReportError, match="text_limit"):
        group.parse("字" * (MAX_TEXT // 3 + 1), "601088.SH", 2022)


@pytest.mark.parametrize("note", [
    "广州白云山医药集团股份有限公司2024年年度报告摘要（修订版）",
    "依据国际会计准则编制", "公司代码：600888", "错误股份有限公司2024年年度报告摘要",
])
def test_group_running_heading_and_basis(note):
    with pytest.raises(ReportError):
        group.parse(BAIYUN.replace("四、", note + "\n四、"), "600332.SH", 2024)


def test_cover_date_must_not_postdate_notice():
    with pytest.raises(ReportError, match="later_cover_date"):
        group.parse(SINOPEC, "600028.SH", 2021, announced=date(2022, 3, 23))
    assert group.parse(SINOPEC, "600028.SH", 2021, announced=date(2022, 3, 25))


def test_revision_after_important_notice_on_cover():
    text = BAIYUN.replace("1.4", "本次披露的是2024年年度报告摘要（修订版）\n1.4")
    with pytest.raises(ReportError, match="revised_document"):
        group.parse(text, "600332.SH", 2024)


@pytest.mark.parametrize("note", [
    "比较报表已追溯调整并重述。", "公司是否需追溯调整或重述以前年度会计数据\n☑是 □否",
])
def test_group_restatement_suppresses_comparative_data(note):
    assert not group.parse(BAIYUN.replace("四、", note + "\n四、"), "600332.SH", 2024).prior


def test_scale_preserves_negative_cents_and_rejects_extra_digits():
    assert group._amount("(1,234.00000001)", 6) == D("-1234000000.01")
    with pytest.raises(ReportError):
        group._amount("1,234.000000001", 6)
    with pytest.raises(ReportError):
        group._amount("1,234.00%", 6)
    with pytest.raises(ReportError):
        group._amount("12,34", 6)


def test_comparison_uses_signed_change_and_printed_precision():
    group._change("33.3%", D(-2), D(-3))
    for invalid in ("-33.3%", "33.30%", "33.3%%"):
        with pytest.raises(ReportError):
            group._change(invalid, D(-2), D(-3))


def test_scope_includes_the_eight_reviewed_gaps_and_binds_parse():
    first = {
        "601088.SH": 2020, "600332.SH": 2022, "600938.SH": 2023,
        "000063.SZ": 2023, "601857.SH": 2020, "600028.SH": 2020,
    }
    expected = {(s, y) for s, low in first.items() for y in range(low, 2026)}
    actual = {
        (s, y) for s in first for y in range(2016, 2027) if group.supports(s, y)
    }
    assert actual == expected and len(actual) == 28
    for symbol, year in expected:
        with pytest.raises(ReportError, match="wrong_issuer"):
            group.parse("未提供发行人", symbol, year)


@pytest.mark.parametrize(("text", "symbol", "year", "reason"), [
    (
        "证券代码(A/H):000063/00763 证券简称(A/H):中兴通讯 公告编号:202501\n"
        "中兴通讯股份有限公司二〇二四年年度报告摘要\n1、重要提示\n"
        "3.3本集团近三年主要会计数据和财务指标\n归属于上市公司普通股股东的净利润 123",
        "000063.SZ", 2024, "ordinary_shareholders_only",
    ),
    (
        "公司代码:600938 公司简称:中国海油 中国海洋石油有限公司 2024年年度报告摘要-1-\f"
        "本公司分别按中国企业会计准则及国际/香港财务报告准则编制财务报告\n"
        "主要财务数据\n(1)主要会计数据\n归属于上市公司股东的净利润 123",
        "600938.SH", 2024, "unverified_accounting_basis",
    ),
    (
        "公司代码:601088 公司简称:中国神华 中国神华能源股份有限公司 2021年年度报告摘要1\f"
        "股息人民币3百万元\n3.1近三年主要会计数据\n单位:百万元",
        "601088.SH", 2021, "unverified_currency",
    ),
    (
        "中国神华能源股份有限公司 2020年度报告摘要 第一节重要提示\n"
        "股票简称 中国神华 中国神华 股票代码 601088 01088 上市交易所 上海证券交易所\n"
        "4.1近三年主要会计数据\n单位:百万元",
        "601088.SH", 2020, "unverified_currency",
    ),
])
def test_scope_gaps_never_fall_through(text, symbol, year, reason):
    assert group.supports(symbol, year)
    with pytest.raises(ReportError, match=reason):
        group.parse(text, symbol, year)


BAIYUN = """公司代码：600332 公司简称：白云山
广州白云山医药集团股份有限公司
2024年年度报告摘要
一、重要提示
1.4 本集团与本公司截至2024年12月31日止年度之财务报告乃按中国企业会计准则编制
审计确认:2024年度本集团实现归属于本公司股东的合并净利润为人民币120,499.99元
\f四、本报告期末主要会计数据和财务指标
4.1 主要会计数据
主要会计数据 2024年 2023年 本年比上年 2022年 2021年 2020年
增减(%)
营业收入（人民币千元） 1,500 1,000 50.00 800 750 600
归属于本公司股东的净利润(人民币 120 100 20.00 80 70 60
千元)
归属于本公司股东的扣除非经常性损 50 100 (50.00) 70 80 90
益的净利润(人民币千元)
经营活动产生的现金流量净额(人民币千元) (15) 10 (250.00) 45 30 15
利润总额(人民币千元) 140 100 40.00 90 80 70
主要会计数据 2024年末 2023年末 本年比上年 2022年末 2021年末 2020年末
增减(%)
"""


def test_five_year_table_retains_printed_thousands_not_finer_cover_cents():
    with localcontext() as caller:
        caller.prec = 4
        caller.traps[Inexact] = True
        item = group.parse(BAIYUN, "600332.SH", 2024)
    assert isinstance(item, Report)
    assert item.revenue == D("1500000") and item.parent_holder_net_profit == D("120000")
    assert item.adjusted_parent_profit == D("50000") and item.act_cash_flow_net == D("-15000")
    assert item.pagenos["adjusted_parent_profit"] == (2,)
    assert set(item.prior) == {2023, 2022}
    assert item.prior[2022]["parent_holder_net_profit"] == D("80000")
    assert item.prior[2022]["act_cash_flow_net"] == D("45000")


def _positive_cash(note):
    # All three cash/profit pairs would qualify if the comparison were admitted.
    text = BAIYUN.replace("(15) 10 (250.00) 45 30 15", "120 120 0.00 120 30 15")
    return text.replace("四、", note + "\n四、")


@pytest.mark.parametrize("note", [
    "本集团对以前年度会计数据进行了追溯调整。",
    "本集团对2023年度合并财务报表进行了追溯调整。",
    "本集团对二〇二二年度的合并财务报表进行\n了追溯重述。",
    "本集团已追溯调整2023年合并财务报表。",
    "本集团重述了以往年度会计数据。",
    "本集团已追溯调整2023年度和2022年度财务报表。",
    "本集团已追溯调整2023年及2022年合并会计报表。",
    "本集团已追溯调整2023、2022年度的合并财务报表。",
    "本集团对2023年度、2022年度财务报表进行了追溯调整。",
])
def test_restatement_retains_all_current_amounts_but_no_history(note):
    original = group.parse(_positive_cash(""), "600332.SH", 2024)
    assert set(original.prior) == {2022, 2023}
    item = group.parse(_positive_cash(note), "600332.SH", 2024)
    assert item.prior == {}
    assert item.pagenos == original.pagenos
    assert item.revenue == D("1500000") and item.parent_holder_net_profit == D("120000")
    assert item.adjusted_parent_profit == D("50000") and item.act_cash_flow_net == D("120000")


@pytest.mark.parametrize("note", [
    "公司是否需追溯调整或重述以前年度会计数据\n□是 ☑否",
    "本集团对以前年度会计数据未进行追溯调整。",
    "2023年度和2022年度财务报表不适用追溯调整。",
    "本集团已追溯调整2023年度和2022年度产量数据。",
    "本期根据新修订的会计准则编制。本报告未经更正。",
])
def test_no_restatement_or_unrelated_revision_keeps_comparisons(note):
    item = group.parse(_positive_cash(note), "600332.SH", 2024)
    assert set(item.prior) == {2022, 2023}


@pytest.mark.parametrize(("note", "reason"), [
    ("母公司单体数据如下", "unverified_scope"),
    ("本表仅为本公司个别财务报表数据", "unverified_scope"),
    ("下表所列为单独财务报表数据。", "unverified_scope"),
    ("本报告为更正版", "revised_document"),
    ("本年度报告摘要系修订稿。", "revised_document"),
    ("本次披露的报告\n为更正版本。", "revised_document"),
])
def test_explicit_parent_only_or_corrected_edition_rejects_whole_report(note, reason):
    with pytest.raises(ReportError, match=reason):
        group.parse(_positive_cash(note), "600332.SH", 2024)


def test_late_note_and_split_scope_remain_binding():
    source = _positive_cash("")
    with pytest.raises(ReportError, match="unverified_scope"):
        group.parse(source + "\f注：上表仅指母公司个别财务报表。", "600332.SH", 2024)
    with pytest.raises(ReportError, match="revised_document"):
        group.parse(source + "\f本报告为\f更正版", "600332.SH", 2024)
    item = group.parse(
        source + "\f本集团对2023年度合并财务报表进行了追溯调整。", "600332.SH", 2024,
    )
    assert not item.prior and item.act_cash_flow_net == D("120000")


@pytest.mark.parametrize(("before", "after"), [
    ("公司代码：600332", "公司代码：600333"),
    ("年度报告摘要", "年度报告摘要（修订版）"),
    ("中国企业会计准则", "国际财务报告准则"),
    ("本集团实现", "母公司实现"),
    ("120,499.99", "120,500.00"),
    ("四、本报告期末", "以下按母公司口径\n四、本报告期末"),
    ("本公司股东的净利润", "本公司普通股股东的净利润"),
    ("归属于本公司股东的扣除", "扣除"),
    ("人民币千元", "人民币百万元"),
    ("经营活动产生的现金", "投资活动产生的现金"),
    ("2023年 本年比上年", "2022年 本年比上年"),
    ("(50.00)", "50.00"),
    ("50 100 (50.00)", "50 100 (50.0)"),
    ("120 100 20.00 80", "120 100 20.00"),
    ("4.1 主要会计数据", "4.1 主要会计数据\n4.1 主要会计数据"),
    ("利润总额(", "母公司口径\n利润总额("),
])
def test_no_interleaving_replacement_or_imputation(before, after):
    assert before in BAIYUN
    with pytest.raises(ReportError):
        group.parse(BAIYUN.replace(before, after), "600332.SH", 2024)


def test_yuan_table_verifies_the_wrapped_cash_change_and_preserves_cents():
    text = """公司代码:600332公司简称:白云山
广州白云山医药集团股份有限公司 2025年年度报告摘要
一、重要提示
1.4 本集团与本公司截至2025年12月31日止年度之财务报告乃按中国企业会计准则编制
审计确认:2025年度本集团实现归属于本公司股东的合并净利润为人民币120.01元
\f四、主要会计数据和财务指标
4.1主要会计数据
主要会计数据 2025年 2024年 本年比上年增 2023年 2022年 2021年
减(%)
营业收入(人民币元) 150.00 100.00 50.00 82.00 64.00 30.00
利润总额(人民币元) 140.00 100.00 40.00 90.00 80.00 70.00
归属于本公司股东的净利润(人民币元) 120.01 100.00 20.01 80.00 70.00 60.00
归属于本公司股东的扣除非经常性损益的净利润(人民币元) 50.00 100.00 (50.00) 70.00 80.00 90.00
经营活动产生的现金流量                           (150.01)
净额(人民币元)        (50.01)       100.00                 45.00   30.00    15.00
主要会计数据2025年末2024年末本年比上年增2023年末2022年末2021年末
减(%)
"""
    item = group.parse(text, "600332.SH", 2025)
    assert item.act_cash_flow_net == D("-50.01")
    assert item.parent_holder_net_profit == D("120.01")
    assert item.prior[2023]["act_cash_flow_net"] == D("45.00")
    with pytest.raises(ReportError):
        group.parse(text.replace("(150.01)", "(150.02)"), "600332.SH", 2025)


def _petrochina(title, table):
    standard = "国际财务报告会计准则" if title == "二零二四" else "国际财务报告准则"
    return f"""中国石油天然气股份有限公司 PETROCHINA COMPANY LIMITED
(于中华人民共和国注册成立之股份有限公司)
(于香港联交所股票代码:857;于上海证券交易所股票代码:601857)
{title}年度业绩公告(年度报告摘要)
1 重要提示
本集团按中国企业会计准则及{standard}编制的{title}年度财务报告
\f2.1 按{standard}编制的主要财务数据
单位:人民币百万元
营业收入 9,999 9,999 0.0 9,999
归属于母公司股东的净利润 6,666 6,666 0.0 6,666
归属于母公司股东权益 500 400 25.0 350
2.2 按中国企业会计准则编制的主要财务数据
单位:人民币百万元
{table}
加权平均净资产收益率(%) 8 9 (1) 7
"""


PETRO21 = _petrochina("二零二一", """项目 2021年 2020年 本年比上年 2019年
增减
营业收入 900 600 50.0% 400
营业利润 175 125 50 100
归属于母公司股东的净利润 150 80 70 45
归属于母公司股东的扣除非经常性损益的 100 (20) 120 30
净利润/(亏损)
经营活动产生的现金流量净额 75 100 (25.0%) 20""")


PETRO24 = _petrochina("二零二四", """2023年2023年本年比上年2022年2022年
项目2024年(追溯后)(a)(追溯前)增减(%)(追溯后)(a)(追溯前)
营业收入 900 600 610 50.0 400 420
营业利润 175 125 120 40.0 100 110
归属于母公司股东的净利润 150 80 85 87.5 45 43
归属于母公司股东的扣除非经常性损益的净利润 100 50 60 100.0 30 29
经营活动产生的现金流量净额 75 100 90 (25.0) 20 15""")


def test_separate_international_section_and_amount_or_percent_changes():
    item = group.parse(PETRO21, "601857.SH", 2021)
    assert item.revenue == D("900000000")
    assert item.parent_holder_net_profit == D("150000000")
    assert item.prior[2020]["adjusted_parent_profit"] == D("-20000000")
    assert item.prior[2019]["act_cash_flow_net"] == D("20000000")
    assert item.pagenos["parent_holder_net_profit"] == (2,)
    for before, after in (
        ("80 70", "80 87.5%"), ("120 30", "80 30"),
        ("2.2 按中国企业会计准则", "2.2 按国际财务报告准则"),
        ("股票代码:601857", "股票代码:601858"),
        ("现金流量净额 75", "现金流量净额 75.0"),
        ("归属于母公司股东的净利润 150", "归属于母公司普通股股东的净利润 150"),
    ):
        assert before in PETRO21
        with pytest.raises(ReportError):
            group.parse(PETRO21.replace(before, after), "601857.SH", 2021)


def test_adjusted_pairs_are_used_to_check_change_only():
    item = group.parse(PETRO24, "601857.SH", 2024)
    assert item.parent_holder_net_profit == D("150000000") and not item.prior
    with pytest.raises(ReportError):
        group.parse(PETRO24.replace("追溯后", "追溯前"), "601857.SH", 2024)
    with pytest.raises(ReportError):
        group.parse(PETRO24.replace("80 85", "85 80"), "601857.SH", 2024)


SHENHUA = """公司代码:601088 公司简称:中国神华
中国神华能源股份有限公司 2024年度报告摘要
1
\f第一节 重要提示
本公司2024年度按中国企业会计准则编制的财务报表
3. 公司主要会计数据和财务指标
3.1 近三年主要会计数据
单位:百万元 币种:人民币
2024年 2023年 2024年比 2022年
2023年增减
(%) 重述后 重述前
营业收入 220 200 10.0 170 160
利润总额 66 60 10.0 50 45
归属于本公司股东的净 55 50 10.0 44 43
利润
归属于本公司股东的扣除非经常性损益的净利润 45 50 (10.0) 40 35
经营活动产生的现金流量净额 36 40 (10.0) 30 30
2024年末 2023年末 2024年末比 2022年末
\f3.3 境内外会计准则下会计数据差异
单位:百万元 币种:人民币
归属于本公司股东的净利润 归属于本公司股东的净资产
2024年 2023年 2024年末 2023年末
按中国企业会计准则 55 50 600 540
按国际财务报告准则 57 53 600 540
"""


def test_shenhua_requires_chinese_profit_bridge_and_excludes_restated_years():
    item = group.parse(SHENHUA, "601088.SH", 2024)
    assert item.parent_holder_net_profit == D("55000000")
    assert item.pagenos["parent_holder_net_profit"] == (2, 3)
    assert not item.prior
    for before, after in (
        ("按中国企业会计准则 55", "按中国企业会计准则 57"),
        ("55 50 600", "55 53 600"),
        ("按中国企业会计准则 55", "按国际财务报告准则 55"),
        ("币种:人民币", "币种:港元"),
        ("经营活动产生的现金", "剔除财务公司影响后经营活动产生的现金"),
        ("重述后 重述前", "重述前 重述后"),
        ("扣除非经常性损益的净利润", "扣除非经常性损益的普通股净利润"),
    ):
        assert before in SHENHUA
        with pytest.raises(ReportError):
            group.parse(SHENHUA.replace(before, after), "601088.SH", 2024)


SINOPEC = """中国石油化工股份有限公司
China Petroleum & Chemical Corporation
2021年年度报告摘要(截至2021年12月31日止)2022年3月25日中国北京1
\f股票简称中国石化中国石油化工股份SINOPECCORP.SINOPECCORP.
股票代码60002800386SNPSNP
股票上市 上海证券交易所香港联合交易所纽约股票交易所伦敦股票交易所
2.3会计数据和财务指标摘要
(1)按中国企业会计准则编制的2021年本公司主要财务数据
截至12月31日止年度
项目2021年2020年调整后2020年调整前本年比上2019年调整后2019年调整前
年增减
人民币百万元 人民币百万元 人民币百万元 (%) 人民币百万元 人民币百万元
营业收入 1,200 1,000 980 20.0 850 840
归属于母公司股东的净利润 120 100 95 20.0 80 82
归属于母公司股东的扣除非经常性损 80 (20) (21) - 70 75
益后的净利润/(亏损)
经营活动产生的现金流量净额 50 100 110 (50.0) 30 27
2021年分季度的主要财务指标
2021年
项目 人民币百万元
一季度 二季度 三季度 四季度 全年
营业收入 300 350 250 300 1,200
归属于母公司股东的净利润 40 30 (20) 70 120
归属于母公司股东的扣除非经常性损益后的净利润 25 20 30 5 80
经营活动产生的现金流量净额 (25) 20 25 30 50
于12月31日
(2)按国际财务报告准则编制的2021年本公司主要会计数据和财务指标
营业收入 3,400 2,000 70.0 500
"""


def test_sinopec_all_quarters_and_total_required_including_sign_reversal():
    item = group.parse(SINOPEC, "600028.SH", 2021)
    assert item.revenue == D("1200000000")
    assert item.adjusted_parent_profit == D("80000000")
    assert item.act_cash_flow_net == D("50000000") and not item.prior
    for before, after in (
        ("股票代码600028", "股票代码600029"),
        ("按中国企业会计准则", "按国际财务报告准则"),
        ("80 (20) (21)", "80 20 (21)"),
        ("30 5 80", "30 6 80"),
        ("25 30 50", "25 30 51"),
        ("一季度 二季度", "二季度 一季度"),
        ("2020年调整前", "2020年调整后"),
        ("现金流量净额 50 100", "现金流量净额 (50) 100"),
        ("人民币百万元", "人民币千元"),
    ):
        assert before in SINOPEC
        with pytest.raises(ReportError):
            group.parse(SINOPEC.replace(before, after), "600028.SH", 2021)
