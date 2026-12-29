"""Offline layouts for published annual summary tables and ambiguous disclosures."""

import re
from dataclasses import FrozenInstanceError
from decimal import Decimal as D
from io import BytesIO
from types import SimpleNamespace

import pytest
from pypdf import PdfWriter

from app.data_sources import annual_report_text as report

SH = """公司代码：600001   公司简称：测试公司
测试股份有限公司
2023 年年度报告摘要
一、重要提示
\f3.1 近 3 年的主要会计数据和财务指标
单位：元 币种：人民币
                          2023年       2022年      本年比上年            2021年
                                                      增减(%)
总资产                  5,000.00     4,000.00            25.00         3,000.00
归属于上市公司股             53.00        50.00             6.00            42.00
东的净资产
营业收入                  1,200.00     1,000.00            20.00           900.00
扣除与主营业务无关的业务
收入和不具备商业实质的收     1,110.00       900.00            23.33           780.00
入后的营业收入
归属于上市公司股
东的净利润                   -75.00      -100.00            25.00            20.00
归属于上市公司股
东的扣除非经常性              -60.00       -50.00           -20.00            10.00
损益后的净利润
经营活动产生的现                  0.00        55.00          -100.00            15.00
金流量净额
基本每股收益（元                -0.0750      -0.1000            25.00           0.0200
／股）
稀释每股收益（元／股）          -0.0600      -0.0500           -20.00           0.0100
\f加权平均净资产收               -2.34       -3.45         增加1.11个百分点         4.23
益率（%）
3.2 报告期分季度的主要会计数据
单位：元 币种：人民币
第一季度 第二季度 第三季度 第四季度
营业收入 300.00 500.00 100.00 300.00
"""

def _line(label, *columns):
    return label.ljust(12) + "".join(c.rjust(18) for c in columns)


SPLIT_ROWS = "\n".join((
    _line("营业收入", "3,857,373,47", "5,212,020,69", "5,212,020,69", "-25.99%",
          "6,278,172,60", "6,278,172,60"),
    _line("", "9.67", "1.14", "1.14", "", "3.61", "3.61"),
    _line("归属于上市公", "-", "11,249,167.9", "11,177,955.6", "", "101,397,108.", "90,295,934.4"),
    _line("司股东的净利", "702,097,387.", "6", "5", "-6,381.09%", "81", "8"),
    _line("润", "85"),
    _line("经营活动产生", "48,514,287.9", "-", "-", "", "-", "-"),
    _line("的现金流量净", "3", "210,631,345.", "210,631,345.", "123.03%",
          "535,848,849.", "535,848,849."),
    _line("额", "", "65", "65", "", "94", "94"),
))
SZ = f"""示例公司2023年年度报告摘要
证券代码：000001、200001 证券简称：示例、示例B
债券代码：123456  债券简称：示例转债
示例股份有限公司 2023 年年度报告摘要
一、重要提示
\f（1）近三年主要会计数据和财务指标
公司是否需追溯调整或重述以前年度会计数据
是
追溯调整或重述原因
会计政策变更
                                                                                 元
                                     2022年         本年比上年增                2021年
                  2023年                              减
                               调整前       调整后     调整后         调整前          调整后
{SPLIT_ROWS}
                                                               2
\f示例股份有限公司 2023年年度报告摘要
基本每股收益              -0.98      0.02     0.02     -5000.00%    0.14     0.13
（元/股）
稀释每股收益（元/股）      -0.88      0.09     0.10     -980.00%     0.10     0.10
加权平均净资产收益率       -0.21%     0.32%    0.31%    -0.52%       2.90%    2.64%
会计政策变更的原因及会计差错更正的情况
（2）分季度主要会计数据
"""


def test_sh_three_year_table_preserves_cents_signs_and_physical_pages():
    item = report.parse(SH, "600001.SH", 2023)
    assert item.revenue == D("1200.00")
    assert item.parent_holder_net_profit == D("-75.00")
    assert item.adjusted_parent_profit == D("-60.00")
    assert item.act_cash_flow_net == D("0.00")
    assert item.assets_total == D("5000.00") and item.parent_equity == D("53.00")
    assert item.basic_eps == D("-0.0750") and str(item.basic_eps) == "-0.0750"
    assert item.weighted_roe == D("-2.34")
    assert item.prior[2022]["parent_holder_net_profit"] == D("-100.00")
    assert item.prior[2021]["revenue"] == D("900.00")
    assert item.pagenos["weighted_roe"] == (3,)
    assert item.pagenos["act_cash_flow_net"] == (2,)
    with pytest.raises(FrozenInstanceError):
        item.revenue = D(0)


def test_sz_split_digits_standalone_minus_and_adjusted_comparisons():
    item = report.parse(SZ, "000001.SZ", 2023)
    assert item.revenue == D("3857373479.67")
    assert item.parent_holder_net_profit == D("-702097387.85")
    assert item.act_cash_flow_net == D("48514287.93")
    assert item.basic_eps == D("-0.98") and item.weighted_roe == D("-0.21")
    assert item.assets_total is None and item.adjusted_parent_profit is None
    assert item.pagenos["parent_holder_net_profit"] == (2,)
    assert item.pagenos["basic_eps"] == (3,)
    assert item.prior == {}


@pytest.mark.parametrize("source,symbol", [(SH, "600001.SH"), (SZ, "000001.SZ")],
                         ids=["sh", "sz"])
@pytest.mark.parametrize("title", [
    "2023年度报告摘要", "2023年年度报告（摘要）", "2024年年度报告_摘要", "2021年年报摘要",
    "2023 年年度报告 ( 摘要 )", "2023 年年报\n摘要",
])
def test_exact_summary_titles_preserve_all_fields_and_pages(source, symbol, title):
    year = int(title[:4])
    original = re.sub(r"202[123](?=\s*年)", lambda m: str(int(m[0]) + year - 2023), source)
    variant = re.sub(rf"{year}\s*年年度报告摘要", title, original)
    assert variant != original
    assert report.parse(variant, symbol, year) == report.parse(original, symbol, year)


@pytest.mark.parametrize("title", [
    "2023年度报告摘要（修订后）", "2023年年度报告（摘要）更正稿",
    "关于披露2023年年度报告_摘要", "子公司2023年年报摘要",
    "2023年年报摘要的公告", "2022年度报告摘要", "2023年年报摘要\n2022年度报告摘要",
    "2023年半年度报告摘要", "2023年度报告_摘要", "2023年年报",
    "2023年年度报告-摘要", "2023年度报告摘要（英文版）", "2023年年报摘要解读",
    "2023年年度报告摘要\n2023年度报告摘要（英文版）",
])
def test_unsupported_or_conflicting_titles_are_rejected(title):
    with pytest.raises(report.ReportError):
        report.parse(SH.replace("2023 年年度报告摘要", title), "600001.SH", 2023)


@pytest.mark.parametrize("old,new", [
    ("600001", "600002"), ("单位：元", "单位：万元"), ("人民币", "美元"),
    ("2022年", "2020年"), ("1,200.00", "1,300.00"),
])
def test_alias_does_not_bypass_issuer_unit_column_or_printed_change(old, new):
    text = SH.replace("2023 年年度报告摘要", "2023年年度报告（摘要）")
    with pytest.raises(report.ReportError):
        report.parse(text.replace(old, new), "600001.SH", 2023)


@pytest.mark.parametrize("title,reason", [
    ("2023年年报摘要（修正稿）", "revised_document"), ("2022年年度报告_摘要", "wrong_report"),
    ("2023年年度报告_\n摘要（修订稿）", "revised_document"),
    ("2023年度报告摘要\n（更正后）", "revised_document"),
])
def test_conflicting_running_title_across_pages_is_rejected(title, reason):
    text = SZ.replace("\f示例股份有限公司 2023年年度报告摘要", "\f示例股份有限公司 " + title)
    with pytest.raises(report.ReportError, match=reason):
        report.parse(text, "000001.SZ", 2023)


def test_currency_and_reordered_year_end_header_do_not_pollute_income():
    text = SH.replace("单位：元 币种：人民币", "单位：人民币元")
    extra = "          2023年末     2022年末      本年末比上年末增减       2021年末\n"
    text = text.replace("总资产", extra + "总资产").replace(
        "营业收入                  1,200.00",
        "        2023年     2022年    本年比上年增减      2021年\n营业收入       1,200.00",
    )
    item = report.parse(text, "600001.SH", 2023)
    assert item.parent_equity == D(53) and item.revenue == D(1200)


def test_cross_page_amount_reassembled_only_when_every_column_matches():
    original = SZ[SZ.index("归属于上市公"):SZ.index("经营活动产生")]
    split = """归属于上市   248,452,258.    -       -   141.40%    258,738,781.   237,620,606.
                                      2
\f示例股份有限公司 2023年年度报告摘要
公司股东的                  57     588,029,855.     600,169,972.                   85             77
净利润                                       51               44
"""
    text = SZ.replace(original, split).replace("       2\n\f示例股份", "       \n\f示例股份")
    item = report.parse(text, "000001.SZ", 2023)
    assert item.parent_holder_net_profit == D("248452258.57")
    assert item.pagenos["parent_holder_net_profit"] == (2, 3)
    with pytest.raises(report.ReportError, match="continuation"):
        report.parse(text.replace("85             77", "85"), "000001.SZ", 2023)


@pytest.mark.parametrize("old,new", [
    ("600001", "600002"), ("600001", "600001、600002"), ("公司代码", "债券代码"),
    ("2023 年年度报告摘要", "2022 年年度报告摘要"), ("年年度报告摘要", "年年度报告"),
    ("年年度报告摘要", "年年度报告摘要（修订稿）"), ("年年度报告摘要", "年年度报告摘要（更正后）"),
    ("单位：元", "单位：万元"), ("单位：元", "金额"), ("币种：人民币", "币种：美元"),
    ("2022年", "2020年"), ("比上年", "季度比较"), ("1,200.00", "12,00.00"),
    ("1,200.00", "1,200.001"), ("1,200.00", "100.00"), ("1,200.00", "不适用"),
    ("东的净利润", "东的扣除非经常性损益的净利润"), ("经营活动产生的现", "投资活动产生的现"),
    ("1,200.00", ""), ("近 3 年的主要会计数据", "近 3 年的其他参考数据"),
    ("3.2 报告期", "营业收入 1,200.00 1,000.00 20.00 900.00\n3.2 报告期"),
])
def test_ambiguous_required_data_or_wrong_document_rejected(old, new):
    assert old in SH
    with pytest.raises(report.ReportError):
        report.parse(SH.replace(old, new), "600001.SH", 2023)


def test_unmarked_replacement_requires_notice_filter_before_parse():
    # The cover of 600338 FY2023 corrected summary 1220732166 lacks a revision label.
    # Its amounts can be read, but the caller must exclude its revision notice externally.
    text = SH.replace("600001", "600338").replace(
        "-75.00      -100.00            25.00", "-215,350,061.73 411,886,089.75 -152.28",
    ).replace("0.00        55.00          -100.00", "298,635,315.97 772,559,508.43 -61.34")
    item = report.parse(text, "600338.SH", 2023)
    assert item.parent_holder_net_profit == D("-215350061.73")
    assert item.act_cash_flow_net == D("298635315.97")
    assert not hasattr(item, "pit_verified") and not hasattr(item, "original")


def test_broken_optional_fields_are_omitted_without_substituting_diluted_eps():
    text = SH.replace("-0.0750", "不适用").replace("-60.00", "??")
    item = report.parse(text, "600001.SH", 2023)
    assert item.basic_eps is None and item.adjusted_parent_profit is None
    assert "basic_eps" not in item.pagenos


def test_adjusted_profit_missing_minus_conflicts_with_printed_change():
    # A dropped minus would turn a loss into a buy/hold input.
    text = SH.replace(
        "-60.00       -50.00           -20.00", "20.00       10.00           -300.00%",
    )
    assert text != SH
    with pytest.raises(report.ReportError, match="adjusted_parent_profit_inconsistent_change"):
        report.parse(text, "600001.SH", 2023)
    verified = text.replace("20.00       10.00", "-20.00       10.00")
    assert report.parse(verified, "600001.SH", 2023).adjusted_parent_profit == D(-20)


COMPACT = """公司代码:000001
合成股份有限公司2023年年度报告摘要
一、重要提示
\f(二)会计数据和财务指标摘要
1、主要会计和财务指标
单位:元
2023年     2022年    本年比上年增减     2021年
营业收入 120 100 20.00% 80
归属于上市公司股东的净利润 (10) 20 (150.00%) 10
扣除非经常性损益后归属于上市公司股东的净利润 (20) 10 -300.00 % 8
\f经营活动产生的现金流量净额 50 40 25.00%(注 1) 20
基本每股收益(元/股) (0.01) 0.02 (150.00%) 0.01
净资产收益率(加权平均) 2.5% 3.5% 下降 1 个百分点 1.8%
注1:经营活动说明。
2、分季度主要会计数据
"""


def test_consolidated_heading_parenthesized_loss_note_and_percent_spacing():
    item = report.parse(COMPACT, "000001.SZ", 2023)
    assert item.parent_holder_net_profit == D(-10) and item.adjusted_parent_profit == D(-20)
    assert item.basic_eps == D("-0.01") and item.weighted_roe == D("2.5")
    assert item.prior[2021]["adjusted_parent_profit"] == D(8)
    assert item.pagenos["act_cash_flow_net"] == (3,)
    assert item.pagenos["adjusted_parent_profit"] == (2,)


@pytest.mark.parametrize("each", [True, False])
@pytest.mark.parametrize("unit,factor", [("元", 1), ("千元", 1000)])
def test_explicit_monetary_units_scale_current_and_comparison_only(each, unit, factor):
    text = COMPACT.replace("单位:元", "" if each else "单位:" + unit)
    if each:
        text = re.sub(
            r"(营业收入|股东的净利润|现金流量净额) ", rf"\1({unit}) ", text,
        )
    item = report.parse(text, "000001.SZ", 2023)
    assert item.revenue == 120 * factor and item.adjusted_parent_profit == -20 * factor
    assert item.act_cash_flow_net == 50 * factor and item.parent_holder_net_profit == -10 * factor
    assert item.prior[2022]["revenue"] == 100 * factor
    assert item.prior[2021]["act_cash_flow_net"] == 20 * factor
    assert item.basic_eps == D("-0.01") and item.weighted_roe == D("2.5")
    assert item.prior[2021]["basic_eps"] == D("0.01")


def test_only_explicit_rmb_table_scales_per_authenticated_copy():
    for unit, scale in (("万元", 10_000), ("百万元", 1_000_000)):
        content = SH.replace("单位：元", "单位："+unit)
        result = report.parse_issuer(content, "600001.SH", 2023)
        assert result.revenue == D(1_200)*scale
        assert result.adjusted_parent_profit == D(-60)*scale
        assert result.basic_eps == D("-0.075")
        for bad in ("", " 币种：美元", " 币种：人民币\n单位：元", " 币种：人民币\n母公司报表"):
            with pytest.raises(report.ReportError):
                report.parse_issuer(content.replace(" 币种：人民币", bad), "600001.SH", 2023)


@pytest.mark.parametrize("recent,old", [(True, True), (False, True), (True, False)])
def test_sh_after_before_groups_are_bound_to_the_age_column_not_count(recent, old):
    digits = "2023年            2022年             本年比上年增减           2021年"
    pos1, pos2 = (digits.index(x) for x in ("2022", "2021"))
    heading = (" "*max(1, pos1-4)+"调整后     调整前" if recent else "")
    if old:
        heading = heading.ljust(pos2-5)+"调整后       调整前"
    page = COMPACT.split("2023年     2022年")[0]+digits+"\n"+heading+"\n"
    for label, current, prev in (
        ("营业收入", 120, 100), ("归属于上市公司股东的净利润", 12, 10),
        ("经营活动产生的现金流量净额", 24, 20),
    ):
        page += f"{label} {current} {prev}" + (" 333" if recent else "")
        page += " 20.00% 112"+(" 113" if old else "")+"\n"
    result = report.parse(page, "000001.SZ", 2023)
    assert result.revenue == D(120) and not result.prior
    assert result.parent_holder_net_profit == D(12)
    with pytest.raises(report.ReportError):
        report.parse(page.replace(heading, heading.strip()), "000001.SZ", 2023)
    with pytest.raises(report.ReportError, match="inconsistent_change"):
        report.parse(page.replace("20.00%", "20.30%"), "000001.SZ", 2023)


def test_one_decimal_yoy_and_labeled_a_share_header():
    source = SH.replace("公司代码", "公司A股代码").replace("1,200.00", "1,200.49")
    source = source.replace("20.00           900", "20.0           900")
    assert report.parse(source, "600001.SH", 2023).revenue == D("1200.49")
    with pytest.raises(report.ReportError, match="inconsistent_change"):
        report.parse(source.replace("1,200.49", "1,200.51"), "600001.SH", 2023)
    with pytest.raises(report.ReportError):
        report.parse(source.replace("600001", "600002"), "600001.SH", 2023)


def test_reviewed_ten_thousand_yuan_needs_explicit_rmb_header_and_exact_cents():
    text = SH.replace("单位：元", "单位：万元").replace("1,200.00", "1,200.000001")
    with pytest.raises(report.ReportError):
        report.parse(text, "600001.SH", 2023)
    item = report.parse(text, "600001.SH", 2023, verified_unit="万元")
    assert item.revenue == D("12000000.01") and item.revenue.as_tuple().exponent == -2
    assert item.prior[2022]["revenue"] == D("10000000")
    assert item.parent_holder_net_profit == D("-750000")
    assert item.basic_eps == D("-0.0750")
    for changed in (
        SH, text.replace("人民币", "美元"), text.replace(" 币种：人民币", ""),
        text.replace("000001", "0000001"), text.replace("万元", "百万元"),
    ):
        with pytest.raises(report.ReportError):
            report.parse(changed, "600001.SH", 2023, verified_unit="万元")


@pytest.mark.parametrize("old,new", [
    ("单位:元", "单位:元\n母公司报表"), ("单位:元", "单位:千元 币种:港元"),
    ("单位:元", "单位:元\n单位:千元"), ("单位:元", "单位:万元"),
    ("单位:元", "单位:百万元"), ("营业收入 ", "营业收入(千元) "),
    ("股东的净利润 (20)", "股东的净利润(千元) (20)"),
    ("股东的净利润 (10)", "普通股股东的净利润 (10)"),
    ("本年比上年增减", "本季度增减"), ("2022年", "2021年"),
    ("2023年     2022年", "2023年末     2022年末"),
    ("(10) 20", "(10 20"), ("(20) 10", "20 10"),
    ("-300.00 %", "300.00 %"), ("120 100 20.00%", "120 100 10 20.00%"),
])
def test_fail_closed_on_conflicting_scope_unit_identity_or_layout(old, new):
    assert old in COMPACT
    with pytest.raises(report.ReportError):
        report.parse(COMPACT.replace(old, new), "000001.SZ", 2023)


def test_bond_codes_require_same_stock_profile_and_separate_bond_evidence():
    text = COMPACT.replace("公司代码:000001", "证券代码:000001\n证券代码:112345 证券简称:20合成01")
    profile = "\n1、公司简介\n股票简称 合成 股票代码 000001"
    text = text.replace("重要提示", "重要提示" + profile)
    with pytest.raises(report.ReportError, match="wrong_issuer"):
        report.parse(text, "000001.SZ", 2023)
    text += "债券名称 债券简称 债券代码\n合成债 20合成01 112345.SZ\n"
    assert report.parse(text, "000001.SZ", 2023).revenue == 120
    for invalid in (text.replace(profile, ""), text.replace("股票代码 000001", "股票代码 000002"),
                    text.replace("112345", "000002"), text.replace("112345.SZ", "112344.SZ")):
        with pytest.raises(report.ReportError, match="wrong_issuer"):
            report.parse(invalid, "000001.SZ", 2023)
    only_profile = text.replace("证券代码:000001\n证券代码:112345 证券简称:20合成01", "")
    assert report.parse(only_profile, "000001.SZ", 2023).symbol == "000001.SZ"


@pytest.mark.parametrize("header,tail", [
    ("                  本年比\n2023年     2022年   上年增   2021年\n减\n"
     "       调整前 调整后    调整后", " 100"),
    ("             2022年1-12月 比上年同期增减\n项目 2023年1-12月\n"
     "          调整前     调整后   调整后", ""),
])
def test_partial_restatement_columns_verify_adjusted_base_and_suppress_prior(header, tail):
    text = COMPACT.split("2023年     2022年", 1)[0] + header + "\n"
    text += f"""营业收入 120 60 100 20.00%{tail}
归属于上市公司股东的净利润 -10 30 20 -150.00%{tail}
归属于上市公司股东的扣除非经常性损益的净利润 -20 30 10 -300.00%{tail}
经营活动产生的现金流量净额 50 5 40 25.00%{tail}
分季度主要会计数据"""
    item = report.parse(text, "000001.SZ", 2023)
    assert item.prior == {} and item.adjusted_parent_profit == -20
    with pytest.raises(report.ReportError, match="inconsistent_change"):
        report.parse(text.replace("-20 30 10", "-20 10 30"), "000001.SZ", 2023)
    with pytest.raises(report.ReportError, match="ambiguous_adjustment"):
        report.parse(re.sub("调整前 +调整后", "调整后 调整前", text), "000001.SZ", 2023)


def test_policy_dates_do_not_supply_table_years_and_no_prior_for_restated_eps():
    text = COMPACT.replace(
        "单位:元", "2023年起首次执行财政部于2022年11月30日发布的准则。\n单位:元",
    ).replace("基本每股收益(元/股)", "基本每股收益(元/股)[注]").replace(
        "注1:", "[注]重新计算2022年、2021年每股收益。\n注1:",
    )
    item = report.parse(text, "000001.SZ", 2023)
    assert item.basic_eps == D("-0.01") and "basic_eps" not in item.prior[2022]
    assert item.prior[2022]["revenue"] == 100
    with pytest.raises(report.ReportError, match="ambiguous_columns"):
        report.parse(text.replace("2023年     2022年", "2022年     2023年"), "000001.SZ", 2023)


@pytest.mark.parametrize("old,replacement", [
    ("3.1", "母公司口径\n3.1"), ("3.1", "按国际财务报告准则编制的3.1"),
    ("会计数据和财务指标", "会计数据和财务指标（单位：美元）"),
    ("会计数据和财务指标", "会计数据和财务指标（单位：人民币万元）"),
    ("会计数据和财务指标", "会计数据和财务指标（经更正）"),
    ("会计数据和财务指标", "会计数据和财务指标（不含财务公司）"),
    ("经营活动产生的现", "剔除财务公司影响后\n经营活动产生的现"),
    ("经营活动产生的现", "按国际财务报告准则\n经营活动产生的现"),
    ("3.1", "证券代码:600002\n3.1"), ("3.1", "其他股份有限公司2023年年度报告摘要\n3.1"),
    ("重要提示", "重要提示\n本文件为修订后的年度报告摘要"),
])
def test_conflicting_basis_or_running_header(old, replacement):
    with pytest.raises(report.ReportError):
        report.parse(SH.replace(old, replacement), "600001.SH", 2023)


@pytest.mark.parametrize("old,replacement", [
    ("3.1", "3.1 （重述后）"), ("3.2", "注：上年数据已追溯调整\n3.2"),
    ("3.1", "公司是否需追溯调整或重述以前年度会计数据\n√是 □否\n3.1"),
])
def test_restatements_outside_table_omit_prior_only(old, replacement):
    item = report.parse(SH.replace(old, replacement), "600001.SH", 2023)
    assert item.revenue == 1200 and not item.prior


def test_unchecked_restatement_template_is_not_an_affirmative():
    for answer in ("", "□是 √否", "□ 是 ☑ 否"):
        sample = SH.replace("3.1", f"公司是否需追溯调整或重述以前年度会计数据\n{answer}\n3.1")
        assert report.parse(sample, "600001.SH", 2023).prior[2022]["revenue"] == 1000


@pytest.mark.parametrize("qualifier", [
    "（不含财务公司）", "经营活动产生的现金流量净额（合并口径） -1 40 -102.5% 20",
    "（不含财务公司）\n经营活动产生的现金流量净额（合并口径） -1 40 -102.5% 20",
])
def test_qualified_cash_or_duplicate_cannot_supply_group_cash(qualifier):
    reason = "ambiguous_act_cash_flow_net_label|unverified_scope"
    with pytest.raises(report.ReportError, match=reason):
        text = COMPACT.replace("基本每股收益", qualifier + "\n基本每股收益")
        report.parse(text, "000001.SZ", 2023)


@pytest.mark.parametrize("marks", [
    "调整前             调整后    调整后", " " * 53 + "调整前 调整后 调整后",
])
def test_adjustment_cannot_straddle_current_year_or_be_displaced(marks):
    text = COMPACT.split("2023年     2022年", 1)[0]
    text += "     2023年                  2022年                本年比上年增减           2021年\n"
    text += marks + "\n营业收入 120 120 100 20.00% 80\n归属于上市公司股东的净利润 30 30 20 50% 20\n"
    text += "经营活动产生的现金流量净额 50 (10) 0 - 20\n"
    with pytest.raises(report.ReportError, match="ambiguous_adjustment"):
        report.parse(text, "000001.SZ", 2023)


def test_zero_comparison_rejects_printed_change():
    with pytest.raises(report.ReportError, match="act_cash_flow_net_inconsistent_change"):
        report.parse(COMPACT.replace("50 40 25.00%", "50 0 87.65%"), "000001.SZ", 2023)


def test_cash_qualifier_in_a_new_page_is_not_a_group_amount():
    text = COMPACT.replace("\f经营", "\f剔除财务公司影响后\n经营")
    with pytest.raises(report.ReportError, match="unverified_scope"):
        report.parse(text, "000001.SZ", 2023)


def test_split_cents_require_column_evidence_and_a_matching_change():
    row = _line("营业收入", "120", "100", "20.00%", "80")
    continuation = _line("", ".00", ".00", "", ".00")
    text = COMPACT.replace("营业收入 120 100 20.00% 80", row + "\n" + continuation)
    item = report.parse(text, "000001.SZ", 2023)
    assert str(item.revenue) == "120.00" and str(item.prior[2021]["revenue"]) == "80.00"
    with pytest.raises(report.ReportError, match="inconsistent_change"):
        report.parse(text.replace(".00 ", ".95 ", 1), "000001.SZ", 2023)
    displaced = COMPACT.replace("120 100 20.00% 80", "    120\n    100\n 20.00%\n     80")
    with pytest.raises(report.ReportError, match="ambiguous_cells"):
        report.parse(displaced, "000001.SZ", 2023)


def test_annotated_statutory_labels_never_substitute_reorganized_comparison_rows():
    text = COMPACT.replace(
        "营业收入 120 100 20.00% 80",
        "营业收入(元)(注) 120 100 20.00% 80\n重组后同口径营业收入(元)(注) 150 100 50.00% 70",
    )
    item = report.parse(text, "000001.SZ", 2023)
    assert item.revenue == 120 and item.prior == {}
    with pytest.raises(report.ReportError, match="missing_revenue"):
        report.parse(text.replace("营业收入(元)(注) 120 100 20.00% 80", ""), "000001.SZ", 2023)


def test_separate_only_confirmed_raised_note_never_trim_ambiguous_decimals():
    class Page:
        def __init__(self, y, size):
            self.y, self.size = y, size

        def extract_text(self, visitor_text):
            cm = [1, 0, 0, 1, 0, 0]
            visitor_text("123.45", cm, [1, 0, 0, 1, 40, 400], None, 12)
            visitor_text("1", cm, [1, 0, 0, 1, 75, self.y], None, self.size)
            visitor_text("、", cm, [1, 0, 0, 1, 80, 406], None, 6)

    text = "营业收入 123.451、\n注：1、说明。"
    assert report._separate_note(Page(406, 8), text) == text.replace("451、", "45\n1、")
    assert report._separate_note(Page(400, 8), text) == text
    assert report._separate_note(Page(406, 12), text) == text
    no_note = text.splitlines()[0]
    assert report._separate_note(Page(406, 8), no_note) == no_note


def test_require_explicit_unit_for_roe_and_omit_comparisons_when_restated():
    text = SH.replace("益率（%）", "益率").replace(
        "单位：元 币种：人民币", "是否重述以前年度会计数据\n√ 是 □ 否\n单位：元 币种：人民币",
    )
    item = report.parse(text, "600001.SH", 2023)
    assert item.weighted_roe is None and "weighted_roe" not in item.pagenos
    assert item.prior == {} and item.revenue == D("1200.00")


@pytest.mark.parametrize("old,new", [
    ("测试股份有限公司", "测试股份有限公司关于披露子公司"),
    ("本年比上年            2021年", "2021年            本年比上年"),
    ("-100.00            25.00            20.00", "-100.00 25.00 20.00\n（扣除特殊损益后）"),
])
def test_external_disclosure_column_order_and_qualified_profit(old, new):
    assert old in SH
    with pytest.raises(report.ReportError):
        report.parse(SH.replace(old, new), "600001.SH", 2023)


@pytest.mark.parametrize("symbol,year", [
    ("600001.SZ", 2023), ("600001", 2023), ("600001.SH", 2023.0), ("600001.SH", 2026),
])
def test_scope(symbol, year):
    with pytest.raises(report.ReportError, match="invalid_scope"):
        report.parse(SH, symbol, year)


@pytest.mark.parametrize("text", [
    "", "\ud800", "\f" * report.MAX_PAGES + SH, pytest.param("股" * 333_334, id="utf8_limit"),
])
def test_invalid_text(text):
    with pytest.raises(report.ReportError):
        report.parse(text, "600001.SH", 2023)


def test_real_pdf_parser_rejects_blank_encrypted_malformed_and_excessive_input():
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    buf = BytesIO()
    writer.write(buf)
    with pytest.raises(report.ReportError, match="empty_pdf"):
        report.extract(buf.getvalue())
    writer.encrypt("test")
    buf = BytesIO()
    writer.write(buf)
    with pytest.raises(report.ReportError, match="encrypted_pdf"):
        report.extract(buf.getvalue())
    for body in (b"html", b"%PDF-truncated", b"%PDF-" + b"x" * report.MAX_BYTES):
        with pytest.raises(report.ReportError):
            report.extract(body)


def test_layout_extract_bounds_and_blank_page_preservation(monkeypatch):
    class Page:
        def __init__(self, text, content=None):
            self.text, self.content = text, content

        def extract_text(self, **kwargs):
            assert kwargs["extraction_mode"] == "layout"
            assert kwargs["layout_mode_scale_weight"] > 1.25
            return self.text

        def get_contents(self):
            return self.content

    fake = SimpleNamespace(is_encrypted=False, pages=[Page("甲"), Page(""), Page("乙")])
    monkeypatch.setattr(report, "PdfReader", lambda _: fake)
    assert report.extract(b"%PDF-1.7") == "甲\f\f乙"
    fake.pages = [Page("x")] * 41
    assert len(report.extract(b"%PDF-1.7").split("\f")) == 41
    fake.pages = [Page("x")] * (report.MAX_PAGES+1)
    with pytest.raises(report.ReportError, match="page_limit"):
        report.extract(b"%PDF-1.7")
    fake.pages = [Page("字" * 333_333), Page("a")]
    with pytest.raises(report.ReportError, match="text_limit"):
        report.extract(b"%PDF-1.7")
    fake.pages = [Page("x"), Page("", SimpleNamespace(get_data=lambda: b"/Im1 Do"))]
    with pytest.raises(report.ReportError, match="unreadable_page"):
        report.extract(b"%PDF-1.7")
