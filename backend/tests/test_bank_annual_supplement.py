"""Offline regression tests for strictly same-version bank evidence."""

from dataclasses import replace
from decimal import Decimal

import pytest

from app.data_sources import bank_annual_supplement as audit
from app.data_sources.annual_report_text import ReportError


def test_integer_cells_and_percent_changes_have_no_tolerance():
    assert audit._signed("(4,023)") == -4023
    assert audit._signed("-12") == -12
    assert audit._rate(Decimal(20001), Decimal(20000)) == Decimal("0.01")
    assert audit._rate(Decimal(19999), Decimal(20000)) == Decimal("-0.01")
    for bad in ("2,20", "1.02", "(3", "-", "上升4", "1,2,003"):
        with pytest.raises(ReportError, match="invalid_amount"):
            audit._signed(bad)
    with pytest.raises(ReportError, match="invalid_rate_base"):
        audit._rate(Decimal(1), Decimal(0))


def test_only_the_exact_source_version_is_eligible(monkeypatch):
    def no_parse(_):
        pytest.fail("unapproved input must not reach PDF parsing")

    monkeypatch.setattr(audit.summary, "_read", no_parse)
    for symbol, year in (
        ("601818.SZ", 2020), ("600015.SH", 2023), ("601818.SH", 2025.0),
        ("601288.SH", 2021), ("601818.SH", 2026),
    ):
        with pytest.raises(ReportError, match="invalid_scope"):
            audit.verify(b"%PDF-1.7\n%%EOF", symbol, year)
    with pytest.raises(ReportError, match="unverified_version"):
        audit.verify(b"%PDF-1.7\nchanged\n%%EOF", "601818.SH", 2024)


def row(text, page=1):
    return audit.summary._Row(page, text, "".join(text.split()))


def test_parent_profit_matches_both_amount_and_percentage_but_not_common_or_adjusted():
    label = "归属于本行股东的净利润"
    annual = row(label + " 1,200 1,500 (20.00) 1,560")
    details = row(label + " 1,200 1,500 (300)")
    assert audit._profit_pair(annual, label, annual=True) == (1200, 1500)
    assert audit._profit_pair(details, label, annual=False) == (1200, 1500)
    for target, suffix in (
        ("归属于本行普通股股东的净利润", " 1200 1500 (20.00) 1560"),
        ("归属于本行股东的扣除非经常性损益的净利润", " 1200 1500 (20.00) 1560"),
        (label, " 1200 1500 20.00 1560"), (label, " 1200 1500 (19.99) 1560"),
        (label, " 1200 - (20.00) 1560"), (label, " 1200 1500 (20.00)"),
    ):
        with pytest.raises(ReportError):
            audit._profit_pair(row(target + suffix), label, annual=True)
    with pytest.raises(ReportError, match="conflicting_profit_change"):
        audit._profit_pair(row(label + " 1200 1500 300"), label, annual=False)


def test_profit_cannot_replace_verified_data_or_mutate_main_results():
    original = audit.summary.BankReport(
        "601818.SH", 2024, Decimal("1.00"), Decimal("0.91"), Decimal(120), Decimal(127),
        {"npl_ratio": (3,)}, "group",
    )
    report = audit._with_profit(original, Decimal(80), Decimal(110), (8, 3, 10, 3))
    assert report.parent_holder_net_profit == 80_000_000
    assert report.prior_parent_holder_net_profit == 110_000_000
    assert report.pagenos["prior_parent_holder_net_profit"] == (3, 8, 10)
    assert original.parent_holder_net_profit is None and original.pagenos == {"npl_ratio": (3,)}
    assert original.npl_ratio == report.npl_ratio
    assert original.prior_npl_ratio == report.prior_npl_ratio
    assert original.provision_coverage == report.provision_coverage
    assert original.prior_provision_coverage == report.prior_provision_coverage
    for invalid in (report, replace(original, basis="bank")):
        with pytest.raises(ReportError, match="unexpected_frozen_evidence"):
            audit._with_profit(invalid, Decimal(1), Decimal(2), (8,))


def test_total_parent_and_quarterly_cells_cannot_be_interchanged():
    label = "归属于本行股东的净利润"
    main = [row("净利润 210 200 5.00 196"), row(label + " 198 180 10.00 175")]
    details = [row("净利润 210 200 10"), row(label + " 198 180 18")]
    assert audit._two_tables(main, details, label) == ((210, 200), (198, 180))
    assert audit._quarters([row(label + " 46 57 44 51", 5)], label, 198) == 5
    with pytest.raises(ReportError, match="inconsistent_quarters"):
        audit._quarters([row(label + " 46 57 44 51")], label, 210)
    for bad in (
        details + details, [details[0], row(label + " 198 179 19")],
        [row("净利润 209 200 9"), details[1]], [details[0], row("扣非" + label + " 198 180 18")],
    ):
        with pytest.raises(ReportError):
            audit._two_tables(main, bad, label)


def test_attribution_is_distinct_and_unprinted_previous_coverage_is_excluded():
    for year in range(2020, 2026):
        assert audit.attribution("601818.SH", year) == "same_statement"
    for year in (2024, 2025):
        assert audit.attribution("600015.SH", year) == "group_narrative"
    with pytest.raises(ReportError, match="missing_ratios"):
        audit.attribution("601818.SH", 2019)
    with pytest.raises(ReportError, match="unverified_version"):
        audit.verify(b"%PDF-1.7\nchanged\n%%EOF", "601818.SH", 2019)


def test_cash_anchor_cannot_reclassify_an_outflow_or_switch_to_standalone():
    main = _rows("经营活动产生的现金流量净额 (123) 42 不适用 28")
    quarters = _rows("经营活动产生的现金流量净额 (120) 8 (1) (10)")
    note = "本集团经营活动产生的现金净流出1.23亿元。"
    assert audit._ceb_cash(main, quarters, _rows(note)) == 1
    for old, new in (("集团", "行"), ("1.23", "1.24"), ("流出", "流入")):
        with pytest.raises(ReportError):
            audit._ceb_cash(main, quarters, _rows(note.replace(old, new)))


def _rows(raw):
    return [row(s, i + 1) for i, s in enumerate(raw.strip().splitlines())]


_CEB_MAIN = """营业收入 360 300 20.00 290
利润总额 240 220 9.09 215
净利润 210 200 5.00 190
归属于本行股东的净利润 198 180 10.00 172
归属于本行普通股股东的净利润=归属于本行股东的净利润-本期宣告发放的优先股股息。"""
_CEB_DETAILS = """利息净收入 220 170 50
手续费及佣金净收入 100 100 0
其他收入 40 30 10
业务及管理费 70 50 20
税金及附加 15 10 5
信用资产减值损失 20 10 10
其他资产减值损失 5 3 2
其他支出 5 5 0
营业外收支净额 (5) (2) (3)
利润总额 240 220 20
所得税费用 30 20 10
净利润 210 200 10
归属于本行股东的净利润 198 180 18"""


def test_same_statement_evidence_binds_both_years_to_group_and_directly_printed_rows():
    note = "报告期内,本集团实现营业收入3.60亿元,同比增长20.00%。实现净利润2.10亿元,同比增长5.00%。"
    main, details = _rows(_CEB_MAIN), _rows(_CEB_DETAILS)
    assert audit._ceb_results(main, details, note) == (198, 180)
    for old, new in (
        ("本集团", "本行"), ("同比增长5.00", "同比下降5.00"), ("3.60", "3.59"),
        ("2.10", "2.09"), ("实现净利润", "本行实现净利润"),
    ):
        with pytest.raises(ReportError):
            audit._ceb_results(main, details, note.replace(old, new))
    for old, new in (
        ("净利润 210 200", "净利润 210 198"), ("30 20 10", "31 20 11"),
        ("40 30 10", "40 31 9"), ("(5) (2) (3)", "5 2 3"),
        ("归属于本行股东", "母行\n归属于本行股东"), ("20 10 10", "20 11 9"),
    ):
        with pytest.raises(ReportError):
            audit._ceb_results(main, _rows(_CEB_DETAILS.replace(old, new)), note)
    with pytest.raises(ReportError, match="unclear_parent_profit"):
        audit._ceb_results(main[:-1], details, note)


def test_same_publication_restatement_requires_column_markers_and_note():
    header = """4.1 近三年主要会计数据和财务指标
项目 2021年 2020年 2021年比2020 2019年
(重述后) 8 年增减(%) (重述后) 8
经营业绩(人民币百万元)
本集团发生同一控制下企业合并事项。本集团对比较报表的相关项目进行了追溯调整。"""
    audit._ceb_header(_rows(header), 2021)
    for old, new in (
        ("2020年", "2018年"), ("重述后", "重述前"), ("追溯调整", "披露"),
        ("人民币百万元", "人民币元"), ("本集团", "本行"),
    ):
        with pytest.raises(ReportError):
            audit._ceb_header(_rows(header.replace(old, new)), 2021)


_HXB = """2.2主要会计数据和财务指标
(单位:百万元)
项目 2024年 2023年 本年比上年增减 2022年
(%)
主要会计数据
营业收入 500 400 25.00 380
利润总额 90 80 12.50 76
归属于上市公司股东的净利润 66 60 10.00 55
项目 2024年末 2023年末 本年末比上年末增减 2022年末
资产总额 1200 1000 20.00 980
负债总额 850 700 21.43 682
归属于上市公司股东的净资产 338 290 16.55 281
归属于上市公司普通股股东的净资产 298 250 19.20 241
利息人民币。在计算基本每股收益及加权平均净资产收益率时
2.3 2024年分季度主要财务数据
(单位:百万元)
项目 第一季度 第二季度 第三季度 第四季度
营业收入 120 130 125 125
归属于上市公司股东的净利润 15 12 19 20
3.1经营业绩概况
报告期内,本集团经营正常。报告期末,本集团资产规模12.00亿元,比上年末增加2.00亿元,增长20.00%。
实现归属于上市公司股东的净利润0.66亿元,比上年增加0.06亿元,增长10.00%。
3.2利润表分析
报告期内,本集团净利润0.70亿元,比上年增加0.05亿元,增长7.69%。
(单位:百万元)
项目 2024年 2023年 增减额 增幅(%)
营业收入 500 400 100 25.00
利润总额 90 80 10 12.50
所得税 20 15 5 33.33
净利润 70 65 5 7.69
3.3资产负债表分析
本集团资产总额12.00亿元,比上年末增加2.00亿元,增长20.00%。
本集团负债总额8.50亿元,比上年末增加1.50亿元,增长21.43%。
3.3.3股东权益变动情况
(单位:百万元)
项目 股本 其他权益 资本 其他综 盈余 一般风 未分配 少数股 股东权
工具 公积 合收益 公积 险准备 利润 东权益 益合计
2024年1月1日 100 40 20 1 10 9 110 10 300
本期增加 - - - - - - 66 3 69
本期减少 - - - - - - 18 1 19
2024年12月31日 100 40 20 1 10 9 158 12 350"""


def test_huaxia_group_narrative_absolute_change_and_group_equity_are_separate():
    current, prior, pages = audit._huaxia(_rows(_HXB), 2024)
    assert (current, prior) == (66, 60)
    assert 8 in pages and 19 in pages
    for old, new in (
        ("增加0.06", "增加0.07"), ("增加0.06", "减少0.06"),
        ("报告期内,本集团经营", "报告期内,本行经营"),
        ("15 12 19 20", "15 12 19 21"), ("利息人民币", "利息美元"),
        ("110 10 300", "109 11 300"), ("66 3 69", "65 4 69"),
        ("净利润 70 65", "净利润 70 64"), ("单位:百万元", "单位:千元"),
        ("实现归属于上市公司", "本行实现归属于上市公司"),
        ("上市公司股东的净利润", "上市公司普通股股东的净利润"),
    ):
        with pytest.raises(ReportError):
            audit._huaxia(_rows(_HXB.replace(old, new)), 2024)
