"""Offline Q1/Q3 issuer layouts. All financial values are synthetic."""

from dataclasses import FrozenInstanceError, asdict
from decimal import Decimal as D
from hashlib import sha256

import pytest

from app.data_sources import quarter_earnings_text as q

PARENT = "归属于上市公司股东的净利润"
ADJUSTED = "归属于上市公司股东的扣除非经常性损益的净利润"
CAPTION = "（一）主要会计数据和财务指标"
FIRST = "本报告期 上年同期 本报告期比上年同期增减"
THIRD = "本报告期 本报告期比上年同期增减 年初至报告期末 年初至报告期末比上年同期增减"
YTD = "年初至报告期末（1-9月） 上年初至上年报告期末（1-9月） 比上年同期增减（%）"


def _doc(quarter=1, *, head=None, profit=None, adjusted=None, unit="单位：元 币种：人民币"):
    title = "第一季度" if quarter == 1 else "第三季度"
    head = head or (FIRST if quarter == 1 else THIRD)
    profit = profit or ("120.20 100.00 20.20%" if quarter == 1 else "120.20 20.20% 900 10%")
    if adjusted is None:
        adjusted = "80 100 -20.00%" if quarter == 1 else "-20 -120% 700 -10%"
    adjusted_row = f"{ADJUSTED}     {adjusted}" if adjusted else ""
    return (
        f"证券代码：000123  证券简称：样例\n样例科技股份有限公司\n2025年{title}报告\n"
        f"重要内容提示：\n一、主要财务数据\n{CAPTION}\n{unit}\n"
        f"项目   {head}\n{PARENT}     {profit}\n{adjusted_row}\n"
        "经营活动产生的现金流量净额   0 0\n"
    )


def _parse(monkeypatch, text, quarter=1, symbol="000123.SZ", year=2025):
    monkeypatch.setattr(q.annual, "extract", lambda _: text)
    return q.parse(b"%PDF-test", symbol, year, quarter)


def test_q1_evidence_amounts_and_units(monkeypatch):
    body = _doc(unit="单位：人民币千元")
    r = _parse(monkeypatch, body)
    assert (r.symbol, r.year, r.quarter) == ("000123.SZ", 2025, 1)
    assert r.issuer == "样例科技股份有限公司" and r.pdf_sha256 == sha256(b"%PDF-test").hexdigest()
    assert r.unit == "千元" and r.currency == "CNY"
    assert r.parent_holder_net_profit == 120200 and r.prior_parent_holder_net_profit == 100000
    assert r.adjusted_parent_profit == 80000 and r.prior_adjusted_parent_profit == 100000
    assert r.single.adjusted_parent_profit.change_text == "-20.00%"
    assert r.single.parent_holder_net_profit.change_pct == D("20.20")
    assert r.comparable and not r.restated and r.issues == ()
    assert r.pagenos == (1,) and r.header[0].line == 6
    assert r.single.parent_holder_net_profit.evidence[0].line == 9
    assert asdict(r)["unit"] == "千元"
    with pytest.raises(FrozenInstanceError):
        r.quarter = 3


def test_q3_single_and_ytd_no_derivation(monkeypatch):
    report = _parse(monkeypatch, _doc(3), 3)
    assert report.parent_holder_net_profit == D("120.20")
    assert report.adjusted_parent_profit == -20
    assert report.ytd.parent_holder_net_profit.current == 900
    assert report.ytd.adjusted_parent_profit.current == 700
    assert report.prior_parent_holder_net_profit is report.prior_adjusted_parent_profit is None
    assert report.single.adjusted_parent_profit.change_pct == -120
    assert report.ytd.adjusted_parent_profit.prior is None and not report.comparable
    assert "no_printed_prior" in report.single.adjusted_parent_profit.issues


def test_stacked_quarter_header_retains_its_distinct_columns(monkeypatch):
    head = (
        "本报告期        本报告期比上年        年初至报告期末       年初至报告期末比上年\n"
        "                   同期增减                                  同期增减"
    )
    doc = _doc(3, head=head)
    report = _parse(monkeypatch, doc, 3)
    assert report.parent_holder_net_profit == D("120.20")
    assert report.ytd.parent_holder_net_profit.current == 900
    with pytest.raises(q.ReportError, match="unverified_columns"):
        _parse(monkeypatch, doc.replace("                   同期增减", "同期增减"), 3)


@pytest.mark.parametrize("note", [
    "本报告期指2025年1月1日至2025年9月30日。",
    "本报告期为2024年7月1日至2024年9月30日。",
    "年初至报告期末指2025年7-9月。",
    "上述指标为母公司口径。",
])
def test_later_scope_and_date_note_cannot_relabel_quarter(monkeypatch, note):
    with pytest.raises(q.ReportError):
        _parse(monkeypatch, _doc(3) + "\n注：" + note, 3)


def test_stamp_printed_on_both_periods_matches_the_issuer_notice(monkeypatch):
    doc = _doc(3) + "本报告期指2025年7月1日至2025年9月30日。年初至报告期末指2025年1-9月。"
    report = _parse(monkeypatch, doc, 3)
    assert report.adjusted_parent_profit == -20


def test_older_q3_cumulative_columns_do_not_become_the_quarter(monkeypatch):
    text = _doc(3, head=YTD, profit="100 80 25", adjusted="(40) 40 (200)")
    report = _parse(monkeypatch, text, 3)
    assert report.parent_holder_net_profit is None and not report.comparable
    assert report.single.parent_holder_net_profit.issues == ("missing_period",)
    assert report.ytd.parent_holder_net_profit.current == 100
    assert report.ytd.adjusted_parent_profit.current == -40
    assert report.ytd.adjusted_parent_profit.prior == 40
    assert report.ytd.adjusted_parent_profit.change_pct == -200


def test_annual_restated_before_and_after_are_not_implicitly_prior_originals(monkeypatch):
    body = _doc(
        head="本报告期 上年同期（调整前）（调整后） 本报告期比上年同期增减（%）",
        profit="120 99 100 20.00", adjusted="0 50 -100 100.00",
    )
    report = _parse(monkeypatch, body)
    assert report.parent_holder_net_profit == 120 and report.prior_parent_holder_net_profit == 100
    assert report.single.parent_holder_net_profit.prior_before == 99
    assert report.adjusted_parent_profit == 0 and report.prior_adjusted_parent_profit == -100
    assert report.restated and not report.comparable
    assert "restated" in report.single.adjusted_parent_profit.issues


@pytest.mark.parametrize(("question", "note", "restated"), [
    ("√是 □否", "", True), ("□是 √否", "", False),
    ("□是 √否", "注：上年同期数据已经追溯调整。", True),
])
def test_prior_restated_note_including_a_later_footnote(monkeypatch, question, note, restated):
    question_line = "公司是否需追溯调整或重述以前年度会计数据？"
    body = _doc().replace(CAPTION, "\n".join([CAPTION, question_line, question])) + note
    report = _parse(monkeypatch, body)
    assert report.restated is restated
    assert report.comparable is not restated and report.prior_parent_holder_net_profit == 100
    assert bool(report.restatement_notes) is restated


def test_later_restatement_note_has_its_own_evidence_page_and_line(monkeypatch):
    report = _parse(monkeypatch, _doc() + "\f\n注：上年同期数据已经追溯调整。")
    assert report.pagenos == (1, 2) and not report.comparable
    assert report.restatement_notes[0].line == 2


def test_original_change_glyphs_and_layout_evidence_survive_normalization(monkeypatch):
    report = _parse(monkeypatch, _doc(adjusted="80  100   −20.00％"))
    metric = report.single.adjusted_parent_profit
    assert metric.change_pct == -20 and metric.change_text == "−20.00％"
    assert metric.evidence[0].text.endswith("80  100   −20.00％")


def test_missing_adjusted_profit_is_not_parent_or_operating_income(monkeypatch):
    report = _parse(monkeypatch, _doc(adjusted=""))
    assert report.adjusted_parent_profit is None and not report.comparable
    assert "missing_row" in report.single.adjusted_parent_profit.issues
    assert report.parent_holder_net_profit == D("120.20")


def test_zero_negative_and_unavailable_are_distinct(monkeypatch):
    report = _parse(monkeypatch, _doc(profit="(15) -20 25%", adjusted="0 — 不适用"))
    assert report.parent_holder_net_profit == -15 and report.prior_parent_holder_net_profit == -20
    assert report.adjusted_parent_profit == 0 and report.prior_adjusted_parent_profit is None
    assert report.single.adjusted_parent_profit.change_text == "不适用"


def test_wrapped_label_and_explicit_unit_do_not_need_a_table_scale(monkeypatch):
    text = _doc(unit="").replace(
        PARENT, "归属于上市公司股东的净利\n润(元)",
    ).replace(ADJUSTED, "归属于上市公司股东的扣除\n非经常性损益后的净利润(元)")
    report = _parse(monkeypatch, text)
    assert report.unit == "元" and report.adjusted_parent_profit == 80
    assert [r.line for r in report.single.adjusted_parent_profit.evidence] == [11, 12]


@pytest.mark.parametrize(("old", "new"), [
    ("000123", "000122"), ("2025年第一季度报告", "2024年第一季度报告"),
    ("第一季度报告", "第三季度报告"), ("第一季度报告", "第一季度报告\n（更正稿）"),
    ("第一季度报告", "第一季度报告（正文）"), ("第一季度报告", "第一季度报告（重述版）"),
    ("第一季度报告", "第一季度报告摘要"), ("样例科技", "其他银行股份有限公司\n样例科技"),
    ("重要内容提示", "重要内容提示\f其他银行股份有限公司2025年第一季度报告\n"),
    ("重要内容提示", "重要内容提示\f其他银行股份有限公司\n2025年第一季度报告\n"),
    ("重要内容提示", "重要内容提示\f证券代码：000124\n2025年第一季度报告\n"),
    ("重要内容提示", "重要内容提示：本公告为修订后的季度报告"),
    (CAPTION, "国际财务报告准则\n" + CAPTION),
    (CAPTION, "母公司财务报表\n" + CAPTION), ("币种：人民币", "币种：美元"),
    ("单位：元", "单位：万元\n单位：元"), (PARENT, PARENT + "（百万元）"),
    (PARENT, "归属于上市公司普通股股东的净利润"),
    (PARENT, "扣除非经常性损益后的\n" + PARENT),
    (ADJUSTED, "归属于母公司普通股股东的净利润"),
    (ADJUSTED, "（扣除优先股股息后）\n" + ADJUSTED),
    ("-20.00%", "20.00%"), ("20.20%", "-20.20%"), ("120.20", "12,0.20"),
    ("20.20%", "20.20"), ("100.00 20.20%", "100.00"),
    ("20.20%", "20.20% 10%"), (FIRST, "本报告期末 年初至报告期末 比上年同期增减"),
    (FIRST, "上年同期 本报告期 比上年同期增减"),
])
def test_changed_scope_identity_profit_or_period_fails_closed(monkeypatch, old, new):
    text = _doc()
    assert old in text
    with pytest.raises(q.ReportError):
        _parse(monkeypatch, text.replace(old, new))


def test_prior_yoy_cannot_mask_a_dropped_sign_or_a_zero_denominator(monkeypatch):
    for change in ("20 10 -300%", "100 0 100%", "1.24 1.25 0.80%"):
        with pytest.raises(q.ReportError):
            _parse(monkeypatch, _doc(adjusted=change))


def test_full_document_caption_is_allowed_with_company_code(monkeypatch):
    body = _doc().replace("第一季度报告", "第一季度报告（全文）").replace("证券代码", "公司代码")
    report = _parse(monkeypatch, body)
    assert report.adjusted_parent_profit == 80 and report.comparable


@pytest.mark.parametrize("head", [
    FIRST, "年初至报告期末 年初至报告期末比上年同期增减 本报告期 本报告期比上年同期增减",
    "本报告期 2024年1-3月 比上年同期增减", "2025年1-6月 2024年1-6月 比上年同期增减",
])
def test_q3_cannot_use_an_ambiguous_or_half_year_single_group(monkeypatch, head):
    with pytest.raises(q.ReportError):
        _parse(monkeypatch, _doc(3, head=head, profit="1 1 0%", adjusted="2 2 0%"), 3)


@pytest.mark.parametrize(("year", "quarter"), [(2025, 2), (2025, True), (2019, 1), (2027, 3)])
def test_bounded_proposed_review_does_not_invoke_a_parser_for_other_periods(year, quarter):
    with pytest.raises(q.ReportError, match="invalid_scope"):
        q.parse(b"", "000123.SZ", year, quarter)
