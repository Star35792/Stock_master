"""Synthetic, point-in-time annual-summary proposals. No database or network."""

from dataclasses import replace
from datetime import date
from decimal import Decimal as D

import pytest

from app.data_sources import annual_cash_extension as source
from app.data_sources.annual_report_text import ReportError
from scripts.ingest import audit_annual_cash_extension as audit
from tests.test_annual_cash_proposal import _doc as pilot_doc, _sample as pilot_sample

SYMBOL = "000333.SZ"


def _parse(body, year=2025):
    return source.parse(pilot_doc(body, SYMBOL, year), SYMBOL, year)


@pytest.mark.parametrize("symbol", tuple(source.pilot.ISSUERS))
@pytest.mark.parametrize("year", (2023, 2024, 2025))
def test_pilot_semantics_preserved_without_reconstructing_a_full_year(symbol, year):
    text, expected = pilot_sample(symbol, year)
    p = source.parse(pilot_doc(text, symbol, year), symbol, year)
    amounts = (p.annual_plan_dps, p.annual_dps, p.interim_dps, p.final_dps)
    if symbol == "601939.SH":
        # The synthetic pilot switches from /share to /10 without printing
        # the interim leg. The extension isolates that ambiguity everywhere.
        expected = (None, None, None, expected[3])
        assert p.issues == ("unverified_annual_denominator",)
        assert any(v.kind == "annual" and v.amount == D("3.800") for v in p.parts)
    assert amounts == tuple(D(x) if x is not None else None for x in expected)
    assert p.full_year_dps == p.annual_dps
    assert p.current_dps == (p.final_dps if p.final_dps is not None else p.annual_plan_dps)
    if p.current_dps:
        assert p.current.tax == "gross" and p.current.status == "proposed"
    if p.full_year:
        assert p.full_year.status == "aggregate"


def test_annual_motion_does_not_replace_or_duplicate_the_interim():
    p = _parse(
        "董事会审议通过的利润分配预案为：公司2025年度利润分配方案为每10股派发现金4元(含税)。"
        "公司每10股派发现金1元(含税)的2025年度中期利润分配方案已实施完毕。"
        "董事会建议派发2025年末期现金股息每10股人民币3元(含税)。"
    )
    assert p.current_dps == D("0.3") and p.full_year_dps is None
    assert p.interim_dps == D("0.1") and p.annual_plan_dps == D("0.4")
    assert p.current.amount == 3 and p.current.per == 10 and p.current.pages == (1,)
    assert "interim" in p.period_flags
    assert any(v.kind == "interim" and v.status == "paid" for v in p.parts)


def test_tax_zero_special_and_original_pages_are_distinct():
    p = _parse(
        "董事会建议派发末期现金股利每10股0.5元（含税）。另派发特别股息每股0.2元（含税）。"
        "\f全年现金股利每10股人民币2.50元（含税）。"
    )
    assert p.full_year_dps == D("0.250") and p.full_year.pages == (2,)
    assert p.current_dps == D("0.05") and p.special_dps == D(".2")
    assert "special" in p.period_flags and p.pagenos == (1, 2)
    p = _parse("董事会审议通过的利润分配预案：本年度公司不派发股息。")
    assert p.current_dps == 0 and p.full_year_dps is None and p.current.per is None
    p = _parse("董事会审议通过的利润分配预案：2025年全年不派发股息。")
    assert p.full_year_dps == 0 and p.current_dps is None


def test_mixed_share_grants_and_exclusion_basis_are_preserved():
    p = _parse(
        "董事会审议通过的利润分配预案：以总股本10,000股扣除回购专户已回购1,000股后的"
        "9,000股为基数，每10股派现金1.5元(含税)，共计派发现金红利1,350.00元。"
        "每10股送红股1股，每10股转增2股。"
    )
    assert p.current_dps == D(".15")
    assert p.basis.total_shares == 10000 and p.basis.excluded_shares == 1000
    assert p.basis.eligible_shares == 9000
    assert p.bonus_per_share == D(".1") and p.transfer_per_share == D(".2")
    assert "stock_distribution" in p.period_flags


@pytest.mark.parametrize("terms", [
    "合计派发现金红利人民币2,000万元，股本20,000万股。",
    "公司已实施每10股派发现金股利5元(含税)的年度利润分配预案。",
    "2024年度每10股派发现金股利3元(含税)。",
    "上年度每股派发现金股利0.1元(含税)。",
    "假设全年现金股利每股人民币0.5元(含税)。",
    "子公司全年现金股利每股人民币0.5元(含税)。",
    "全年现金股利每股人民币0.5元(税后)。",
    "全年现金股利每股人民币0.5元。",
    "每10股派发现金股利10元/股(含税)。",
    "每股派发现金股利港元1元(含税)。",
    "每股派发现金股利1.0\f2元(含税)。",
    "每股派发现金股利1元(含税)，后撤销。",
    "全年股利每股0.2元（含税）。本年中期每股0.3元（含税）股息。",
])
def test_total_only_paid_or_ambiguous_is_not_an_offer(terms):
    p = _parse("董事会审议通过的利润分配预案：" + terms)
    assert p.current_dps is p.full_year_dps is None


def test_cover_and_announcement_year_are_both_bound():
    text = pilot_doc("董事会建议派发末期现金股息每股1元(含税)。", SYMBOL)
    for old, new in [
        ("000333", "000001"), ("美的集团", "其他集团"), ("2025", "2024"),
        ("年度报告摘要", "年度报告摘要（修订版）"),
    ]:
        with pytest.raises(ReportError):
            source.parse(text.replace(old, new), SYMBOL, 2025)
    with pytest.raises(ReportError):
        source.parse(text, SYMBOL, 2025, announced=date(2025, 4, 1))


def _row(year, amount, *, end=None, shares="10,000"):
    p = _parse(
        f"董事会审议通过的利润分配预案：以总股本{shares}股为基数，"
        f"{year}年全年现金股利每10股人民币{amount}元(含税)，"
        "不送红股，不以资本公积金转增股本。", year,
    )
    return audit.Row(
        SYMBOL, year, date(year + 1, 4, 1), end, date(2026, 12, 28),
        year, str(year), f"doc-{year}", None, p,
    )


def test_amendment_stops_only_after_its_own_announcement():
    later = date(2026, 5, 15)
    prior, current = _row(2024, "1.2"), _row(2025, "1.0", end=later)
    result = audit.compare(prior, current)
    assert result.announced == date(2026, 4, 1) and result.invalidated == later
    assert result.direction == "lower" and result.reason is None
    for changed in (date(2025, 6, 1), current.day):
        result = audit.compare(replace(prior, invalidated=changed), current)
        assert result.reason == "superseded_before_comparison" and result.direction is None
    assert audit.compare(prior, _row(2025, "0.5", shares="20,000")).direction is None
    assert audit.compare(prior, replace(current, proposal=None)).reason == "incomplete_full_year"
    with pytest.raises(ValueError):
        audit.compare(prior, replace(current, year=2026))
    with pytest.raises(ValueError):
        audit.compare(prior, replace(current, symbol="000001.SZ"))


def test_no_pair_bridges_a_gap_or_an_uncertain_denominator():
    a, b, c = _row(2022, "1"), _row(2024, "2"), _row(2025, "3")
    c = replace(c, proposal=replace(c.proposal, transfer_per_share=None))
    proof = audit._summary({(r.symbol, r.year): r for r in (a, b, c)})
    assert proof["possible_pairs"] == proof["full_year_pair_upper_bound"] == 1
    assert proof["comparable_printed_pairs"] == proof["changes"] == 0
    assert proof["excluded"] == {"unverified_no_stock_distribution": 1}
    assert not proof["numerical_floor_met"]


def test_issuer_unambiguously_switching_to_per_one_without_interim_is_quarantined():
    p = _parse(
        "董事会审议通过的利润分配预案：每10股派发末期现金股利1.23元(含税)。"
        "加上已派发中期股息，2025年全年股息每股3.21元(含税)，合计约1,234千元。"
    )
    assert p.current_dps == D(".123") and p.current.kind == "final"
    assert p.full_year_dps is p.rollup_dps is None
    assert p.parts[-1].per == 1 and p.parts[-1].amount == D("3.21")
    assert p.issues == ("unverified_annual_denominator",)


def test_bounded_ordinary_motion_excludes_other_security_header_and_shareholder_letter():
    body = (
        "请关注本报告第三节“财务”。公司经本次董事会审议通过的利润分配预案为："
        "每10股派发现金红利1.7元（含税），不以公积金转增股本"
        "董事会决议通过的本报告期优先股利润分配预案：每股派发现金2元（含税）。"
        "二、致股东：全年营业收入增长。"
    )
    p = _parse(body)
    assert p.current_dps == D(".17") and len(p.parts) == 1
    assert not p.full_year and p.transfer_per_share == 0


def test_explicit_tax_carry_applies_to_matching_components_only():
    body = (
        "董事会审议通过的2025年度利润分配预案：每10股派发现金股利人民币0.50元(含税,下同)。"
        "连同已派发的2025年度中期现金股利总额人民币50亿元(每10股派发现金股利人民币1.30元)，"
        "2025年全年共派发现金股利人民币70亿元(每10股派发现金股利人民币1.80元)。"
    )
    p = _parse(body)
    assert p.current_dps == D(".05") and p.full_year_dps == D(".18")
    assert "explicit_tax_carry" in p.period_flags
    for failed in (
        body.replace(",下同", ""), body.replace("1.80", "1.70"),
        body.replace("1.30元", "1.30元(税后)"), body.replace("1.30元", "1.30港元"),
    ):
        assert _parse(failed).full_year is None


def test_annual_label_inside_rate_and_year_end_capital_are_not_confused():
    body = (
        "公司董事会建议以本公司2025年末普通股总股本1,000股为基数，"
        "每10股普通股全年共计派发现金股利5.00元(含税)。"
        "其中，2025年中期已按每10股普通股派发现金股利2.00元(含税)；"
        "2025年末期拟以每10股普通股派发现金股利3.00元(含税)。"
    )
    p = _parse(body)
    assert p.full_year_dps == D(".50") and p.current_dps == D(".30")
    assert p.interim_dps == D(".20") and p.basis.total_shares == 1000
    assert _parse(body.replace("5.00", "4.99")).status == "conflict"
    plain = _parse(
        "公司董事会建议以本公司2025年末普通股总股本1,000股为基数，每10股现金分红1元(含税)。"
    )
    assert plain.current.kind == "annual_plan" and plain.full_year is None


@pytest.mark.parametrize("terms", [
    "公司2025年度现金股利为0.7元/股(含税)，扣除2025年半年度现金股利0.3元/股(含税)后，"
    "董事会建议派发2025年度末期现金股利0.4元/股(含税)。",
    "经董事会审议通过的2025年度利润分配预案，拟每股派发现金红利0.7元(含税)，"
    "其中，2025年半年度已完成每股派发现金红利0.3元(含税)，本次每股派发现金红利0.4元(含税)。",
    "公司2025年末期分红方案为：在2025年半年度已实施每股派发现金红利0.3元(含税)基础上，"
    "2025年度末期拟每股派发现金红利0.4元(含税)，即2025年度累计每股派发现金红利0.7元(含税)。",
    "本公司董事会建议2025年半年度派发股息每股人民币0.3元(含税)。"
    "本公司董事会建议2025年年度派发股息每股人民币0.7元(含税)，"
    "包含2025年半年度已完成派发股息每股人民币0.3元(含税)。本次建议派发末期股息每股人民币0.4元(含税)。",
    "公司已于2026年1月实施2025年中期利润分配方案，每股派发现金红利0.3元(含税)。"
    "公司2025年年度利润分配方案拟为每股派发现金红利0.4元(含税)。"
    "2025年度公司的现金分红(包括上述2025年中期已分配的现金红利)总方案为每股派发现金红利0.7元(含税)。",
])
def test_three_explicit_printed_rates_in_same_units_form_only_a_supplement(terms):
    body = "董事会决议通过的本报告期利润分配预案：" + terms
    p = _parse(body)
    assert p.rollup_dps == D(".7") and p.current_dps == D(".4")
    assert p.full_year is None and p.annual_dps is None
    assert p.rollup.pages == (1,) and p.rollup.kind == "annual_rollup"
    assert _parse(body.replace("0.7", "0.8")).rollup is None
    assert _parse(body.replace("0.7元", "0.7元(税后)")).rollup is None


def test_previous_special_is_paid_and_does_not_reappear_as_the_current_or_main_aggregate():
    p = _parse(
        "利润分配预案：以2025年末公司总股本1,000股为基数，每10股派发现金红利4元(含税)。"
        "公司已于2025年11月完成2025年特别分红利润分派，每10股派送现金3元(含税)。"
        "本次拟实施的现金分红与2025年已实施的特别分红合并计算，2025年度每10股累计派送现金7元(含税)。"
    )
    assert p.current_dps == D(".4") and p.full_year is None and p.rollup_dps == D(".7")
    assert p.parts[1].kind == "special" and p.parts[1].status == "paid"


def test_separate_quarter_motion_and_later_printed_sum_do_not_make_a_full_year():
    p = _parse(
        "董事会审议的利润分配预案：审议了《关于2025年前三季度利润分配方案的议案》，"
        "拟向全体股东每10股派发现金红利3元(含税)，该利润分配方案为公司2025年度利润分配的一部分。"
        "审议通过了《2025年年度利润分配方案》，拟向全体股东每10股派送现金4元(含税)。"
        "根据上述两项利润分配方案，2025年度公司将向全体股东每10股共计派发现金红利7元(含税)。"
    )
    assert p.rollup_dps == D(".7") and p.current_dps == D(".4") and p.full_year is None
    assert p.parts[0].kind == "first_three_quarters" and p.parts[0].status == "proposed"


@pytest.mark.parametrize("terms", [
    "本年全年实现利润2亿元,本公司拟每股派发现金1元(含税)。",
    "全年每股收益2.00元，董事会拟每股派发现金1元(含税)。",
    "考虑已派发中期，年度派发现金股息每股人民币1元(含税)。",
    "2025年公司暂不进行利润分配，待发行后择机再审议。",
    "公司已派发中期现金股利每10股1元(含税)，本次每10股派发现金股利2元(含税)。",
])
def test_similar_cues_are_not_printed_full_year_sums(terms):
    p = _parse("董事会审议通过的利润分配预案：" + terms)
    assert p.full_year_dps is p.rollup_dps is None


def test_same_document_fingerprint_covers_receipt_clock_and_decoded_content(monkeypatch):
    k = (SYMBOL, 2025)
    d = audit.Document(
        *k, date(2026, 4, 1), None, 1, "id", date(2026, 12, 28), "pdf", "request", None,
        pilot_doc("董事会审议的利润分配预案：每股派发现金红利0.4元(含税)。"),
    )
    monkeypatch.setattr(audit, "_scopes", lambda: {"ordinary": (k,)})
    monkeypatch.setattr(audit, "ORIGINALS", audit._evidence({k: d}))
    end = date(2026, 4, 30)
    index = audit.im.issuer.Index(*k, d.day, end, "matched", d.official_id, 1, ())
    monkeypatch.setattr(audit, "version_window", lambda keys: ({k: index}, {"updated": 1}))
    rows, proof = audit.audit({k: d})
    assert proof["total"]["current"] == 1 and not proof["pit_verified"]
    assert rows[k].invalidated == end and proof["screen"]["updated"] == 1
    assert proof["originals_sha256"] == audit.ORIGINALS and d.invalidated is None
    unresolved = audit._as_known(d, replace(index, status="unresolved_first_notice"))
    assert unresolved.invalidated == d.day and audit._review(unresolved).proposal is None
    for event in (
        replace(index, official_id="foreign"), replace(index, invalidated=None),
        replace(index, invalidated=date(2026, 3, 30)), replace(index, status="missing"),
    ):
        with pytest.raises(ValueError, match="window"):
            audit._as_known(replace(d, invalidated=end), event)
    for altered in (
        replace(d, text=d.text.replace("0.4", "0.5")), replace(d, batch_id=2),
        replace(d, received=date(2026, 4, 1)), replace(d, invalidated=date(2026, 4, 20)),
    ):
        with pytest.raises(ValueError, match="changed original"):
            audit.audit({k: altered})


def test_same_day_conflict_keeps_evidence_but_cannot_supply_comparable_rates():
    prior, current = _row(2024, "0.4"), _row(2025, "0.5")
    conflict = replace(current, invalidated=current.day)
    assert audit.compare(prior, conflict).reason == "superseded_before_comparison"
    pairs = audit._summary({(r.symbol, r.year): r for r in (prior, conflict)})
    assert pairs["comparable_printed_pairs"] == pairs["full_year_pair_upper_bound"] == 0


def _both(terms):
    text = pilot_doc("董事会审议通过的利润分配预案为：" + terms, SYMBOL)
    return source.pilot.parse(text, SYMBOL, 2025), source.parse(text, SYMBOL, 2025)


_RATE = "每10股派发现金红利2元（含税）"


@pytest.mark.parametrize(("terms", "issue"), [
    ("本次不分红的议案未获通过。", "rejected_motion"),
    ("本次不分红。该议案未获董事会通过。", "rejected_motion"),
    (_RATE + "。该方案未获股东大会批准。", "rejected_motion"),
    (_RATE + "，该方案未能获得股东大会批准。", "rejected_motion"),
    (_RATE + "，该方案未获2025年年度股东大会批准。", "rejected_motion"),
    ("本公司若满足利润目标，" + _RATE + "。", "conditional_terms"),
    ("若满足利润目标。" + _RATE + "。", "conditional_terms"),
    (_RATE + "。上述方案须满足利润目标才实施。", "conditional_terms"),
    ("本次" + _RATE + "，已于2026年3月10日实施完毕。", "already_paid"),
    ("本次" + _RATE + "，已于2026年3月10日全部实施完毕。", "already_paid"),
    ("本次" + _RATE + "，于2026年3月10日实施完毕。", "already_paid"),
    (_RATE + "。上述款项已于2026年3月10日实施完毕。", "already_paid"),
    (_RATE + "，本年度末期股息已于2026年3月10日实施完毕。", "already_paid"),
    ("以总股本1亿股为基数，" + _RATE + "，总额400万元。", "conflicting_cash_total"),
    ("以总股本1亿股为基数，" + _RATE + "，总额0.04亿元。", "conflicting_cash_total"),
    ("以总股本1亿股为基数。" + _RATE + "，总额400万元。", "conflicting_cash_total"),
    ("以1亿股为基数，" + _RATE + "。该方案共派发现金红利400万元。", "conflicting_cash_total"),
    ("以1亿股为基数，末期拟派发现金红利总额400万元，每10股2元(含税)。",
     "conflicting_cash_total"),
    ("中期每10股派发现金红利1元(含税)，以总股本1亿股为基数，末期" + _RATE + "，总额400万元。",
     "conflicting_cash_total"),
    ("每股派发现金红利2元（含税）/10股。", "conflicting_units"),
    (_RATE + "，折合每股0.3元。", "conflicting_units"),
    (_RATE + "，末期每10股派发现金红利3元（含税）。", "conflicting_current_period"),
    ("仅向H股股东" + _RATE + "。", "other_security"),
    ("仅向b股股东" + _RATE + "。", "other_security"),
    ("公司境外上市外资股" + _RATE + "。", "other_security"),
    ("仅向H股股东发放。" + _RATE + "。", "other_security"),
    ("仅向港股股东发放，" + _RATE + "。", "other_security"),
])
def test_both_readers_quarantine_ineligible_or_conflicting_board_motions(terms, issue):
    pilot, extended = _both(terms)
    for report in (pilot, extended):
        assert report.status in ("unknown", "conflict") and issue in report.issues
        assert report.annual_plan_dps is report.final_dps is report.annual_dps is None
    assert extended.current is extended.rollup is extended.full_year is None


@pytest.mark.parametrize("terms", [
    ("本次" + _RATE + "，尚需股东大会批准。"),
    ("本次" + _RATE + "，若派息股数变化，维持每股现金分红比例不变。"),
    ("向全体A股及H股股东" + _RATE + "。"),
    ("向A股股东" + _RATE + "。"),
    ("以总股本100,025,000股为基数，" + _RATE + "，共派发现金红利2,001万元。"),
])
def test_common_gross_distribution_and_pending_approval_remain_proposals(terms):
    pilot, extended = _both(terms)
    assert pilot.annual_plan_dps == extended.current_dps == D(".2")
    assert pilot.status == extended.status == "proposed"
    assert pilot.approval_pending == extended.approval_pending == ("尚需" in terms)


def test_another_period_total_does_not_contaminate_a_single_explicit_final():
    pilot, extended = _both(
        "以总股本100,000,000股为基数，末期" + _RATE + "，加上中期，"
        "全年合计派发现金红利40,000,000元。"
    )
    assert pilot.final_dps == extended.current_dps == D(".2")
    for report in (pilot, extended):
        assert report.basis.total_cash is report.parts[0].total_cash is None
        assert report.annual_dps is None and not report.issues


def test_a_prior_period_base_does_not_verify_or_contradict_the_final_amount():
    pilot, extended = _both(
        "中期以1亿股为基数。末期" + _RATE + "，总额400万元。"
    )
    for report in (pilot, extended):
        assert report.final_dps == D(".2") and "conflicting_cash_total" not in report.issues
        assert "unverified_share_period" in report.issues
