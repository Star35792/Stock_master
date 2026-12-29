"""Synthetic layouts and independent, exact cross-footing checks. No network or database."""

from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace

import pytest

from app.data_sources import bank_annual_full as full
from app.data_sources.annual_report_text import ReportError


def pair(current, prior):
    return full.Pair(Decimal(current), Decimal(prior))


@pytest.fixture
def accounts():
    return full.Accounts(
        assets=pair(2000, 1800), liabilities=pair(1500, 1380), equity=pair(500, 420),
        profit=pair(200, 120), principal=pair(1000, 800), accrued_interest=pair(30, 15),
        gross_loans=pair(1030, 815), net_loans=pair(990, 773),
        amortised_allowance=pair(40, 42), oci_allowance=pair(10, 6),
    )


@pytest.fixture
def ratios():
    return full.Quality(pair("2.00", "3.75"), pair("250.00", "160.00"), pair("5.00", "6.00"))


def test_amount_pairs_and_rates_require_both_allowances_but_only_amortised_reduces_net(
    accounts, ratios,
):
    accounts.check()
    assert accounts.total_allowance == pair(50, 48)
    ratios.check(accounts, pair(20, 30))
    with pytest.raises(ReportError, match="inconsistent_net_loans"):
        replace(accounts, net_loans=pair(980, 767)).check()
    with pytest.raises(ReportError, match="inconsistent_group_ratios"):
        ratios.check(replace(accounts, oci_allowance=pair(10, 5)), pair(20, 30))
    with pytest.raises(ReportError, match="inconsistent_group_ratios"):
        ratios.check(accounts, pair(20, 31))
    with pytest.raises(ReportError, match="inconsistent_group_ratios"):
        replace(ratios, provision_coverage=pair(200, 140)).check(accounts, pair(20, 30))
    with pytest.raises(ReportError, match="inconsistent_group_ratios"):
        replace(ratios, loan_provision_ratio=pair("5.01", 6)).check(accounts, pair(20, 30))
    with pytest.raises(ReportError, match="inconsistent_principal"):
        replace(accounts, accrued_interest=pair(31, 15)).check()
    with pytest.raises(ReportError, match="unbalanced"):
        replace(accounts, equity=pair(500, 419)).check()


def test_half_up_at_the_printed_precision_no_tolerance():
    assert pair(201, 199).percent_of(pair(20000, 20000)) == pair("1.01", "1.00")
    with pytest.raises(ReportError, match="ratio_base"):
        pair(20, 30).percent_of(pair(1000, 0))


def test_group_bank_and_summary_are_independent_even_when_ratios_match(accounts, ratios):
    # The standalone profit happens to equal neither group nor parent.
    solo = replace(accounts, equity=pair(450, 397), assets=pair(1950, 1777), profit=pair(190, 110))
    evidence = full.CompanionAudit(
        symbol="601288.SH", year=2025, announced="2026-03-31", summary_id="1", full_id="2",
        summary_sha256="a" * 64, full_sha256="b" * 64, group=accounts, standalone=solo,
        parent_equity=pair(480, 400), minority_equity=pair(20, 20),
        parent_profit=pair(193, 116), minority_profit=pair(7, 4),
        nonperforming_loans=pair(20, 30), quality=ratios, summary_pages={}, full_pages={},
    )
    summary = {
        "assets": accounts.assets, "liabilities": accounts.liabilities, "equity": accounts.equity,
        "gross_loans": accounts.gross_loans, "net_loans": accounts.net_loans,
        "principal": accounts.principal, "accrued_interest": accounts.accrued_interest,
        "amortised_allowance": accounts.amortised_allowance, "profit": accounts.profit,
        "parent_equity": evidence.parent_equity, "minority_equity": evidence.minority_equity,
        "parent_profit": evidence.parent_profit,
        "nonperforming_loans": evidence.nonperforming_loans,
    }
    evidence.reconcile(summary, ratios)
    assert evidence.companion_only
    assert evidence.parent_holder_net_profit == 193000000
    assert evidence.prior_parent_holder_net_profit == 116000000
    for name in summary:
        with pytest.raises(ReportError, match="different_summary"):
            evidence.reconcile({k: v for k, v in summary.items() if k != name}, ratios)
        with pytest.raises(ReportError, match="different_summary"):
            evidence.reconcile({**summary, name: pair(
                summary[name].current, summary[name].prior + 1,
            )}, ratios)
    with pytest.raises(ReportError, match="different_summary_ratios"):
        evidence.reconcile(summary, replace(ratios, npl_ratio=pair(2, 4)))
    with pytest.raises(ReportError, match="unverified_consolidation"):
        replace(evidence, parent_profit=solo.profit).check()
    with pytest.raises(ReportError, match="unverified_consolidation"):
        replace(evidence, minority_equity=pair(20, 21)).check()
    with pytest.raises(ReportError, match="unverified_consolidation"):
        replace(evidence, group=solo, standalone=accounts).check()


def test_same_filing_adjusted_prior_and_footnote_markers():
    name = "归属于母公司股东的净利润"
    assert full._annual((name + " 200 180 191 160",), 2023, name) == pair(200, 191)
    assert full._annual((name + " 180 160 150",), 2022, name) == pair(180, 160)
    label = "不良贷款率"
    assert full._annual((label + " 8 1.01 1.03 1.05 1.32",), 2023, label, 8) == pair("1.01", "1.05")
    for line in (
        name + " 200 - 191 160", name + " 200 180 160", name + " 200 180 191 160 150",
        "归属于母公司普通股股东的净利润 200 180 191 160",
        "扣除非经常性损益后" + name + " 200 180 191 160",
    ):
        with pytest.raises(ReportError):
            full._annual((line,), 2023, name)
    with pytest.raises(ReportError):
        full._annual((label + " 9 1.01 1.03 1.05 1.32",), 2023, label, 8)


def test_loans_reconcile_with_interest_and_each_class(ratios):
    example = """贷款五级分类分布情况
人民币百万元,百分比除外
项目 2025年12月31日 2024年12月31日
金额 占比(%) 金额 占比(%)
正常 950 95.00 730 91.25
关注 30 3.00 40 5.00
不良贷款 20 2.00 30 3.75
次级 10 1.00 12 1.50
可疑 5 0.50 8 1.00
损失 5 0.50 10 1.25
小计 1,000 100.00 800 100.00
应计利息 30 - 15 -
合计 1,030 - 815 -"""
    result = full._grades(example.splitlines(), 2025, ratios.npl_ratio)
    assert result == (pair(1000, 800), pair(30, 15), pair(1030, 815), pair(20, 30))
    for old, new in [
        ("2025年", "2023年"), ("人民币", "美元"), ("损失 5", "损失 6"), ("关注 30", "关注 20"),
        ("3.75", "3.76"), ("815", "816"), ("1,000", "1,00"), ("应计利息 30", "应计利息 -"),
    ]:
        with pytest.raises(ReportError):
            full._grades(example.replace(old, new).splitlines(), 2025, ratios.npl_ratio)


def test_separate_entities_signed_minority_and_unambiguous_column_order():
    header = "本集团本行2024年2023年2024年2023年附注七" + "12月31日" * 4
    full._group_and_bank_header(header, 2024)
    for broken in (
        header.replace("本集团本行", "本行本集团"), header + header,
        header.replace("2023年", "2022年", 1), header.replace("12月", "6月"),
    ):
        with pytest.raises(ReportError, match="wrong_columns"):
            full._group_and_bank_header(broken, 2024)
    row = ("归属于母公司", "股东权益合计 700 660 680 649")
    label = "归属于母公司股东权益合计"
    assert full._both(row, label) == (pair(700, 660), pair(680, 649))
    assert full._minority(("少数股东损益 2 (1) - -",), "少数股东损益") == pair(2, -1)
    with pytest.raises(ReportError, match="mixed_consolidation"):
        full._minority(("少数股东损益 2 (1) 2 -",), "少数股东损益")
    with pytest.raises(ReportError):
        full._both(row + row, label)
    with pytest.raises(ReportError, match="wrong_amount_sign"):
        full._both(("减:准备 (1) 2 (3) (3)",), "减:准备", deduction=True)


def _schedule(entity, period, oci):
    basis = "以公允价值计量且其变动计入其他综合收益的发放贷款和垫款"
    return (
        entity, f"{period}年12月31日", "阶段一 阶段二 阶段三 合计", "整个存续期预期信用损失",
        "以摊余成本计量的发放贷款和垫款余额 100 10 5 115",
        "减:损失准备 (1) (2) (4) (7)",
        "以摊余成本计量的发放贷款和垫款账面价值 99 8 1 108",
        basis + " 90 10 - 100",
        basis + f"损失准备 ({oci}) - - ({oci})",
    )


def test_four_distinct_schedules_exact_loss_totals_and_no_other_year():
    schedules = [
        _schedule("本集团", 2025, 10), _schedule("本行", 2025, 7),
        _schedule("本集团", 2024, 6), _schedule("本行", 2024, 5),
    ]
    group, solo = full._loss_tables(schedules, 2025)
    assert group[-1] == pair(10, 6)
    assert solo[-1] == pair(7, 5)
    for bad in (
        schedules[:-1], schedules + schedules[:1], schedules[:-1] + [_schedule("本行", 2023, 5)],
        schedules[:-1] + [_schedule("本集团", 2024, 6)],
    ):
        with pytest.raises(ReportError):
            full._loss_tables(bad, 2025)
    for old, new in (
        ("阶段一", "阶段三"), ("(7)", "(6)"), ("(2)", "2"), ("(10) - - (10)", "(10) - - -"),
        ("99 8 1 108", "99 7 1 107"), ("计入其他综合收益", "计入当期损益"),
    ):
        changed = tuple(x.replace(old, new) for x in schedules[0])
        with pytest.raises(ReportError):
            full._loss_tables([changed, *schedules[1:]], 2025)


def test_fy21_only_comparative_loss_schedule_excludes_printed_accrued_interest():
    principal, interest, cost = pair(200, 150), pair(8, 6), pair(195, 140)
    notes = (principal, interest, cost)
    full._stage_scope(2021, pair(208, 150), pair(195, 134), *notes)
    full._stage_scope(2022, pair(208, 156), pair(195, 140), *notes)
    for year, gross, carrying in (
        (2022, pair(208, 150), pair(195, 134)),
        (2021, pair(208, 156), pair(195, 140)),
        (2021, pair(200, 150), pair(187, 134)),
        (2021, pair(208, 150), pair(195, 135)),
        (2021, pair(208, 149), pair(195, 134)),
    ):
        with pytest.raises(ReportError, match="inconsistent_stage_scope"):
            full._stage_scope(year, gross, carrying, *notes)


def test_definitions_require_no_interest_in_bases_and_both_oci_numerators():
    oci = "其中贷款减值准备余额包括核算至其他综合收益项下的票据与福费廷的减值准备余额"
    notes = (
        "8、不良贷款余额(不含应计利息)除以发放贷款和垫款总额(不含应计利息)。"
        "9、贷款减值准备余额除以不良贷款余额(不含应计利息)," + oci
        + "10、贷款减值准备余额除以发放贷款和垫款总额(不含应计利息)," + oci
    )
    full._ratio_notes(notes, 2024)
    for broken in (notes.replace(oci, "", 1), notes[:-1], notes.replace("不含", "含", 1)):
        with pytest.raises(ReportError, match="unverified_oci_scope"):
            full._ratio_notes(broken, 2024)
    for year in (2021, 2023):
        with pytest.raises(ReportError, match="ambiguous_restatement"):
            full._ratio_notes(notes, year)


def test_verify_rejects_other_issuers_years_versions_and_invalid_bodies(monkeypatch):
    body, brief = b"%PDF-1.7\nbody\n%%EOF", b"%PDF-1.7\nbrief\n%%EOF"
    for symbol, year in (("601288.SZ", 2023), ("601288.SH", 2020), ("601288.SH", 2023.0)):
        with pytest.raises(ReportError, match="invalid_scope"):
            full.verify(body, symbol, year, brief)
    for bad in (b"", b"not-pdf", body[:-7], body.decode()):
        with pytest.raises(ReportError, match="invalid_pdf"):
            full.verify(bad, "601288.SH", 2023, brief)
    with pytest.raises(ReportError, match="unverified_version"):
        full.verify(body, "601288.SH", 2023, brief)
    profile = full._FILINGS[2023]._replace(
        full_sha256=sha256(body).hexdigest(), summary_sha256=sha256(brief).hexdigest(),
    )
    monkeypatch.setitem(full._FILINGS, 2023, profile)
    monkeypatch.setattr(full, "PdfReader", lambda _: SimpleNamespace(is_encrypted=False, pages=[0]))
    with pytest.raises(ReportError, match="unverified_version"):
        full.verify(body, "601288.SH", 2023, brief + b" ")
    with pytest.raises(ReportError, match="wrong_page_count"):
        full.verify(body, "601288.SH", 2023, brief)
    monkeypatch.setattr(full, "PdfReader", lambda _: SimpleNamespace(is_encrypted=True))
    with pytest.raises(ReportError, match="invalid_pdf"):
        full.verify(body, "601288.SH", 2023, brief)
    monkeypatch.setattr(full, "MAX_BYTES", len(body) - 1)
    with pytest.raises(ReportError, match="invalid_pdf"):
        full.verify(body, "601288.SH", 2023, brief)
