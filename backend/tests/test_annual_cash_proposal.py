"""Synthetic proposals only. Names and templates identify the eight approved layouts."""

from dataclasses import FrozenInstanceError
from decimal import Decimal as D

import pytest

from app.data_sources import annual_cash_proposal as cash
from app.data_sources.annual_report_text import ReportError


def _doc(body, symbol="000333.SZ", year=2025):
    issuer = cash.ISSUERS[symbol]
    cover = f"{issuer} {year} 年年度报告摘要\n证券代码：{symbol[:6]}\n"
    profile = "二、公司简介\n"
    if symbol == "600028.SH":
        en = "China Petroleum & Chemical Corporation" if year < 2025 else ""
        title = "年年度" if year < 2025 else "年度"
        cover = (
            f"{issuer}\n{en}\n{year}{title}报告摘要\n（截至{year}年12月31日止）\n"
            f"{year + 1}年3月22日 中国北京\n1\f"
        )
        profile += (
            "股票简称 中国石化 中国石油化工股份\n股票代码 600028 00386\n"
            "股票上市证券交易所 上海证券交易所 香港联合交易所\n"
        )
    return cover + "一、重要提示\n" + body + "\n" + profile


def _parse(body, symbol="000333.SZ", year=2025):
    return cash.parse(_doc(body, symbol, year), symbol, year)


def _sample(symbol, year):
    match symbol:
        case "000001.SZ":
            return (
                "董事会审议通过的普通股利润分配预案为：拟以本行"
                f"{year}年12月31日的总股本10,000,000股为基数，{year}年全年以每10股"
                f"派发现金股利人民币5.05元(含税)，其中：{year}年中期已按每10股"
                f"派发现金股利人民币2.25元(含税)；{year}年末期拟以每10股"
                "派发现金股利人民币2.80元(含税)。"
            ), (None, "0.505", "0.225", "0.28")
        case "601288.SH":
            return (
                "本行董事会建议按照每10股人民币1.300元（含税）向普通股股东派发"
                f"{year}年度末期股息。加上已派发中期股息，{year}年全年股息"
                "每10股人民币2.600元（含税）。"
            ), (None, "0.260", None, "0.130")
        case "601398.SH":
            return (
                f"董事会建议派发{year}年末期普通股现金股息，每10股人民币1.600元（含税）。"
                "全年派发现金股息合计每10股人民币3.200元（含税）。"
            ), (None, "0.320", None, "0.160")
        case "601939.SH":
            return (
                f"董事会建议向全体股东派发{year}年末期现金股息，每股人民币0.208元（含税）。"
                f"考虑已派发的{year}年度中期股息后，{year}年全年现金股息"
                "每10股人民币3.800元（含税）。"
            ), (None, "0.380", None, "0.208")
        case "000002.SZ":
            return (
                f"{year}年度公司不派发股息，不送红股，也不进行资本公积转增股本。"
            ), ("0", None, None, None)
        case "000333.SZ":
            return (
                f"公司{year}年度利润分配方案为：每10股派发现金42元(含税)。"
                f"公司每10股派发现金5元(含税)的{year}年中期利润分配方案已实施完毕。"
                f"公司本次{year}年末利润分配方案为每10股派发现金分红人民币37元(含税)。"
            ), ("4.2", None, "0.5", "3.7")
        case "600519.SH":
            return (
                "年度利润分配拟向全体股东每股派发现金红利25.020元（含税）。"
            ), ("25.020", None, None, None)
        case "600028.SH":
            return (
                "建议派发末期现金股利每股人民币0.115元(人民币,含税)，"
                f"加上{year}年半年度已派发现金股利每股人民币0.085元(含税)，"
                f"{year}年全年现金股利每股人民币0.200元(含税)。"
            ), (None, "0.200", "0.085", "0.115")
    raise AssertionError(symbol)


@pytest.mark.parametrize("symbol", tuple(cash.ISSUERS))
@pytest.mark.parametrize("year", (2023, 2024, 2025))
def test_eight_pilot_issuers_and_three_years_are_read_without_cross_period_inference(symbol, year):
    body, expected = _sample(symbol, year)
    report = _parse(body, symbol, year)
    assert report.symbol == symbol and report.year == year and report.issuer == cash.ISSUERS[symbol]
    observed = report.annual_plan_dps, report.annual_dps, report.interim_dps, report.final_dps
    assert observed == tuple(None if x is None else D(x) for x in expected)
    assert not report.issues and report.pagenos == ((2,) if symbol == "600028.SH" else (1,))
    if symbol == "000002.SZ":
        assert report.status == "zero" and report.bonus_per_share == report.transfer_per_share == 0
    else:
        assert report.status == "proposed"
    if report.interim_dps is not None:
        assert [p.status for p in report.parts if p.kind == "interim"] == ["paid"]
    if symbol == "000001.SZ":
        assert report.basis.total_shares == report.basis.eligible_shares == 10000000
        assert report.parts[0].per == 10 and report.parts[0].amount == D("5.05")
    with pytest.raises(FrozenInstanceError):
        report.year = 2018


PLAN = (
    "董事会审议通过的利润分配预案：以总股本1,000,000股为基数，\n"
    "每10股派发现金红利1.20元（含税），共计派发现金红利120,000.00元（含税），"
    "每10股送红股2股，以资本公积金向全体股东每10股转增3股。尚需股东大会审议。"
)


def test_unit_shares_bonus_transfer_and_pending_approval_have_separate_evidence():
    result = _parse(PLAN.replace("\n", "\f"))
    assert result.basis.eligible_shares == 1000000 and result.basis.total_cash == 120000
    assert result.annual_plan_dps == D(".12") and result.annual_dps is None
    assert result.bonus_per_share == D(".2") and result.transfer_per_share == D(".3")
    assert result.approval_pending and result.parts[0].tax == "gross"
    assert result.parts[0].pages == (2,) and result.pagenos == (1, 2)


@pytest.mark.parametrize("change", [
    ("000333", "000222"), ("美的集团", "其他集团"), ("2025 年", "2024 年"),
    ("年度报告摘要", "年度报告全文"), ("年度报告摘要", "年度报告摘要（修订版）"),
    ("利润分配预案", "利润分配预案\n\f其他公司股份有限公司2025年年度报告摘要\n"),
])
def test_scope_and_revision_are_mandatory(change):
    with pytest.raises(ReportError):
        cash.parse(_doc(PLAN).replace(*change), "000333.SZ", 2025)


def test_unknown_and_tax_net_never_become_cash_or_an_explicit_zero():
    for text in (
        "公司拟不送红股，也不以资本公积转增股本。",
        "公司利润分配预案：共计派发现金红利120,000.00元（含税）。",
        "公司利润分配方案：优先股每股派发现金股利1元（含税）。",
        "公司利润分配预案：2024年每股派发现金红利1元（含税）。",
        "公司利润分配方案：每股派发现金红利1元（税后）。",
        "公司利润分配方案：每股派发现金股利1元。",
        "公司利润分配预案：每股派发现金股利1美元（含税）。",
    ):
        result = _parse(text)
        assert result.status == "unknown" and result.annual_plan_dps is None
        assert result.annual_dps is None


def test_repeated_rate_is_not_summed_and_conflict_never_selects_the_last_or_first():
    msg = "利润分配预案：每股派发现金股利0.20元（含税）。"
    assert _parse(msg + msg).annual_plan_dps == D(".20")
    for bad in (
        msg + msg.replace("0.20", "0.25"),
        PLAN.replace("120,000.00", "120,000.01"),
        _sample("000001.SZ", 2025)[0].replace("5.05", "5.06"),
    ):
        result = _parse(bad)
        assert result.status == "conflict"
        assert result.annual_plan_dps is result.annual_dps is result.final_dps is None


def test_no_final_dividend_does_not_erase_interim_or_imply_zero_year():
    result = _parse("利润分配预案：中期已派发现金红利每股0.20元（含税）。本次不再派发股息。")
    assert result.final_dps == 0 and result.interim_dps == D(".20")
    assert result.annual_dps is None


def test_separate_final_and_annual_totals_are_not_competing_per_share_amounts():
    body = (
        "1.5本行董事会建议按照每10股人民币1.200元(含税)向普通股股东派发2024年度末期股息,"
        "合计人民币400.30亿元(含税)。加上已派发中期股息,2024年全年股息每10股人民币"
        "2.300元(含税),合计人民币800.60亿元(含税)。"
        "2024年度利润分配方案将提请2024年度股东大会审议。"
    )
    report = _parse(body, "601288.SH", 2024)
    assert report.status == "proposed" and not report.issues and report.approval_pending
    assert report.final_dps == D(".120") and report.annual_dps == D(".230")
    assert report.interim_dps is None and report.annual_plan_dps is None
    assert report.basis.total_kind == "final" and report.basis.total_cash == 40030000000
    assert [p.total_cash for p in report.parts] == [40030000000, 80060000000]
    assert all(p.total_unit == "亿元" for p in report.parts)


def test_dated_first_half_period_is_interim_not_a_second_final():
    period = "2024年1月1日至2024年6月30日"
    text = (
        period + "期间的现金股息,每10股人民币1.400元(含税),共计分派股息约人民币510.50亿元。"
        "本行董事会建议派发2024年末期普通股现金股息,每10股人民币1.610元(含税)。"
    )
    r = _parse(text, "601398.SH", 2024)
    assert r.status == "proposed" and not r.issues
    assert r.interim_dps == D(".140") and r.final_dps == D(".161") and r.annual_dps is None
    assert r.parts[0].total_approximate and r.parts[0].total_cash == 51050000000
    assert r.basis.total_cash is None
    for bad in ("2023年1月1日至2023年6月30日", "2024年1月1日至2024年9月30日"):
        other = _parse(text.replace(period, bad), "601398.SH", 2024)
        assert other.interim_dps is None and other.annual_dps is None
        assert other.final_dps == D(".161")


def test_other_financial_year_and_paid_interim_text_cannot_qualify_new_proposal():
    past = "2024年度利润分配方案。向全体股东每10股派发现金1元(含税)。"
    assert _parse(past).status == "unknown"
    earlier = (
        "利润分配方案：已派发2025年中期股利，本次董事会建议派发末期现金股利，每股0.1元(含税)。"
    )
    result = _parse(earlier)
    assert result.final_dps == D(".1") and result.parts[0].status == "proposed"
    assert result.interim_dps is None


@pytest.mark.parametrize("prose", [
    "分派现金红利人民币0.8元/股（含税）", "分配现金股利税前每股0.80元",
    "分派现金股息每股人民币0.8元（含税）", "向全体股东每10股派发现金8.00元（含税）",
])
def test_cny_reverse_unit_or_per_ten_preserves_the_original_rate(prose):
    result = _parse("本年度利润分配预案：" + prose + "，管理费用合计2万元。")
    assert result.annual_plan_dps == D(".8") and result.annual_dps is None
    assert result.basis.total_cash is result.parts[0].total_cash is None


def test_share_basis_keeps_treasury_shares_and_record_date_reference_separate():
    text = (
        "利润分配预案：以总股本1,000,000股扣除回购专户已回购30,000股后的970,000股为基数，"
        "每10股派现金0.5元(含税)，共计派发现金红利48,500元。"
        "股权登记日前总股本发生变化时，保持每股分配比例不变。"
    )
    result = _parse(text)
    assert result.basis == cash.Basis(
        1000000, 30000, 970000, D("48500"), "fixed_dps", True, "annual_plan",
    )
    for old, new in (("30,000", "40,000"), ("970,000", "975,000"), ("48,500", "48,501")):
        item = _parse(text.replace(old, new))
        assert item.status == "conflict" and item.annual_plan_dps is None
    floating = _parse(
        "利润分配预案：以实施分配时股权登记日总股本为基数，每股派发现金1元(含税)。"
        "总股本变化时维持分红总额不变。"
    )
    assert floating.basis.adjustment == "fixed_total"
    assert floating.basis.record_date_basis and floating.basis.eligible_shares is None


def test_special_dividend_is_neither_the_base_payout_nor_an_annual_aggregate():
    report = _parse("利润分配方案：每股派发现金1元（含税）及每股另派发特别股息0.5元（含税）。")
    assert report.special_dps == D(".5") and report.annual_plan_dps == D("1")
    assert report.annual_dps is None


@pytest.mark.parametrize("item", [
    "假设每股派发现金1元(含税)", "并非不派发现金红利", "不能理解为公司不派发现金红利",
    "每股派发现金红利不低于1元(含税)", "上年度每股派发现金股利1元(含税)",
    "以1,000股为基数每股派发现金红利0.\f5元(含税)", "子公司每股派发股息0.5元(含税)",
])
def test_non_binding_foreign_or_split_terms_are_not_an_offer(item):
    result = _parse("利润分配预案：" + item + "。")
    assert result.status == "unknown" and result.annual_plan_dps is None


@pytest.mark.parametrize("text", [
    "本公司2025年已派发现金股利每10股1元（含税）。",
    "公司每10股派发现金5元（含税）的2025年度利润分配方案已实施完毕。",
])
def test_completed_payments_cannot_become_a_new_board_proposal(text):
    report = _parse("利润分配方案：" + text)
    assert report.status == "unknown" and report.annual_plan_dps is None
    assert report.parts[0].status == "paid" and "already_paid" in report.issues


@pytest.mark.parametrize("text", [
    "全年不分红。中期已派发现金股利每股0.1元（含税）。",
    "末期股息每股人民币0.2元(含税),加上已派发中期股息,全年股息为每股0.1元(含税)。",
    "每10股派发现金红利1.50元/股(含税)。",
])
def test_contradictory_rates_or_units_preserve_evidence_but_block_use(text):
    report = _parse("利润分配方案：" + text)
    assert report.status == "conflict"
    assert report.final_dps is report.annual_dps is report.interim_dps is None


@pytest.mark.parametrize(("count", "cash", "valid"), [
    ("1亿", "2,000万元", True), ("1亿", "0.20亿元", True),
    ("1亿", "400万元", False), ("1亿", "0.04亿元", False),
    ("100,025,000", "2,000万元", False), ("100,025,000", "2,001万元", True),
    ("100,024,999", "2,000万元", True), ("100,024,999", "2,000.0万元", False),
    ("102,500,000", "0.20亿元", False), ("102,500,000", "0.21亿元", True),
    ("100,000,002", "20,000,000元", True), ("100,000,003", "20,000,000元", False),
])
def test_printed_total_resolution_in_the_original_unit_including_half_up(count, cash, valid):
    report = _parse(
        f"利润分配预案：公司以总股本{count}股为基数，向全体股东每10股派发现金红利2元（含税），"
        f"共派发现金红利{cash}。"
    )
    assert report.parts[0].total_cash is not None and not report.parts[0].total_approximate
    assert report.status == ("proposed" if valid else "conflict")
    assert report.annual_plan_dps == (D(".2") if valid else None)
    assert ("conflicting_cash_total" in report.issues) is not valid


@pytest.mark.parametrize("printed", [
    "总额约400万元", "共派发现金红利人民币约400万元", "合计0.04亿元左右",
])
def test_approximate_printed_total_is_evidence_not_an_exact_cash_reconciliation(printed):
    p = _parse("利润分配预案：以1亿股为基数，每10股派发现金红利2元（含税），" + printed + "。")
    assert p.parts[0].total_approximate and p.parts[0].total_cash == 4_000_000
    assert p.annual_plan_dps == D(".2") and "conflicting_cash_total" not in p.issues


def test_paid_interim_and_pending_final_with_date_after_rate_stay_separate():
    body = (
        "利润分配预案：中期每10股派发现金红利1元（含税），已于2026年1月3日实施完毕，"
        "末期每10股派发现金红利3元（含税），尚需股东大会批准。"
    )
    p = _parse(body)
    assert [part.status for part in p.parts] == ["paid", "proposed"]
    assert p.interim_dps == D(".1") and p.final_dps == D(".3") and p.approval_pending
    assert p.status == "proposed" and not p.issues
