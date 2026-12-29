"""One synthetic disclosure group and an independent A-share comparison basket."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Context, Decimal as D, Inexact, localcontext
from hashlib import sha256
from zoneinfo import ZoneInfo

import pytest

from app.utils.trading_session import SHANGHAI, session_settle_at
from scripts.research import fund_overweight as fund

A, B, C, DDD = "600001.SH", "000001.SZ", "300999.SZ", "688001.SH"
Q = date(2025, 9, 30)
DAY = date(2025, 10, 31)
CLOSE = datetime(2025, 10, 31, 15, tzinfo=SHANGHAI)
SETTLED = session_settle_at(DAY)
AUDIT = SETTLED + timedelta(days=3)
P = fund.Portfolio("portfolio-1", ("class-A", "class-C"))
R = fund.Portfolio("portfolio-2", ("class-B",))
PLAN = fund.Comparison(
    quarter_end=Q, trade_date=DAY, session_confirmed=True,
    portfolios=(P, R), benchmark_symbols=(A, B, C),
)


def _report(portfolio, positions, revision=1):
    pub = CLOSE - timedelta(days=3-revision)
    return fund.Disclosure(
        portfolio_id=portfolio.portfolio_id, quarter_end=Q, source_name="confirmed_filing",
        document_sha256=sha256(f"{portfolio.portfolio_id}/{revision}/{positions}".encode()).hexdigest(),
        revision=revision, published_at=pub, first_observed_at=pub+timedelta(hours=1),
        confirmed=True, complete_a_share_scope=True, currency="CNY",
        expected_symbols=tuple(positions), expected_total_cny=sum(map(D, positions.values()), D(0)),
        holdings=tuple(fund.Holding(k, D(v)) for k, v in positions.items()),
    )


def _valuation(symbol, shares):
    return fund.Valuation(
        symbol=symbol, trade_date=DAY, source_name="eastmoney", release_id="synthetic-release",
        currency="CNY", observed_at=SETTLED, close=D(2), free_shares_a=D(shares),
        total_shares=D(2*shares), float_market_cap=D(2*shares),
        trusted_unadjusted_close=D("2.00"), close_observed_at=SETTLED,
    )


FIRST = _report(P, {A: 20, DDD: 50})
SECOND = _report(R, {A: 10, B: 20})
CAPS = (_valuation(A, 10), _valuation(B, 40), _valuation(C, 50))


def _observe(reports=(FIRST, SECOND), caps=CAPS, plan=PLAN, when=AUDIT):
    return fund.diagnose(plan=plan, disclosures=reports, valuations=caps, as_of=when)


def _blocked(result, reason):
    assert result["status"] == "blocked" and not result["members"]
    assert result["digest_scope"] == "plan_and_report_only"
    assert result["disclosed_total_cny"] is result["basket_float_market_cap_cny"] is None
    return next(gap for gap in result["gaps"] if gap["reason"] == reason)


def test_nonoverlap_keeps_both_denominators_and_no_zero_or_index_inference():
    result = _observe()
    assert result["digest_scope"] == "plan_report_and_visible_inputs"
    assert result["version"] == "fund_overweight_v1" and result["status"] == "ok"
    assert result["ex_post"] and result["research_only"] and result["diagnostic_only"]
    assert not any(result[k] for k in (
        "pit_verified", "execution_eligible", "market_wide",
        "full_holdings_inferred", "evidence_authenticated",
    ))
    assert result["disclosure_cutoff"] == CLOSE and result["as_of"] == AUDIT
    assert result["latest_valuation_observed_at"] == result["latest_close_observed_at"] == SETTLED
    assert result["valuation_observed_after_close"] and result["benchmark_settled_at"] == SETTLED
    assert result["share_unit"] == "shares" and result["currency"] == "CNY"
    assert result["valuation_release"] == "synthetic-release"
    assert result["portfolio_ids"] == [P.portfolio_id, R.portfolio_id]
    assert result["compared_count"] == 2 and len(result["inputs_sha256"]) == 64
    assert result["disclosed_total_cny"] == 100 and result["basket_float_market_cap_cny"] == 200
    members = {m["symbol"]: m for m in result["members"]}
    assert members[A]["disclosed_weight"] == D("0.3")
    assert members[A]["benchmark_weight"] == D("0.1")
    assert members[A]["overweight"] == D("0.2") and members[B]["overweight"] == D("-0.2")
    assert members[C]["benchmark_weight"] == D("0.5") and not members[C]["disclosed"]
    assert members[C]["disclosed_weight"] is members[C]["disclosed_value_cny"] is None
    assert members[DDD]["disclosed_weight"] == D("0.5") and not members[DDD]["benchmark_member"]
    assert members[DDD]["benchmark_weight"] is members[DDD]["float_market_cap_cny"] is None
    assert members[C]["overweight"] is members[DDD]["overweight"] is None


def test_disjoint_complete_scopes_have_no_comparable_member_and_keep_independent_totals():
    result = _observe([_report(P, {DDD: 10}), _report(R, {})])
    assert result["status"] == "no_overlap" and result["compared_count"] == 0
    assert result["disclosed_total_cny"] == 10 and result["basket_float_market_cap_cny"] == 200
    assert len(result["members"]) == 4 and all(m["overweight"] is None for m in result["members"])


def test_first_observation_publication_and_revision_time_are_separate_from_valuation_and_audit():
    corrected = _report(P, {A: 50, B: 20}, 2)
    prior = _observe()
    early = replace(corrected, first_observed_at=CLOSE.astimezone(UTC))
    result = _observe([early, FIRST, SECOND])
    assert result["disclosed_total_cny"] == 100
    assert [r["selected"] for r in result["disclosures"]] == [False, True, True]
    assert result["disclosures"][1]["document_sha256"] == corrected.document_sha256
    assert next(r for r in result["members"] if r["symbol"] == A)["disclosed_weight"] == D(".6")
    assert result["inputs_sha256"] != prior["inputs_sha256"]
    later = replace(corrected, first_observed_at=CLOSE+timedelta(microseconds=1))
    excluded = _observe([FIRST, SECOND, later])
    assert excluded["members"] == prior["members"] and len(excluded["excluded_after_close"]) == 1
    future = replace(corrected, first_observed_at=AUDIT+timedelta(microseconds=1))
    assert _observe([FIRST, SECOND, future]) == prior
    gap = _blocked(_observe([FIRST, replace(SECOND, first_observed_at=SETTLED)]),
                   "missing_disclosure_at_close")
    assert gap["portfolio_id"] == R.portfolio_id


@pytest.mark.parametrize("change,reason", [
    ({"quarter_end": date(2025, 6, 30)}, "unexpected_disclosure"),
    ({"revision": 2}, "broken_revision_chain"),
    ({"revision": True}, "invalid_revision"),
    ({"source_name": " "}, "unconfirmed_disclosure_or_currency"),
    ({"document_sha256": "bad"}, "unconfirmed_disclosure_or_currency"),
    ({"document_sha256": SECOND.document_sha256}, "reused_document"),
    ({"currency": "USD"}, "unconfirmed_disclosure_or_currency"),
    ({"confirmed": False}, "unconfirmed_disclosure_or_currency"),
    ({"complete_a_share_scope": False}, "incomplete_a_share_scope"),
    ({"published_at": CLOSE}, "invalid_publication_time"),
    ({"published_at": CLOSE-timedelta(days=31)}, "invalid_publication_time"),
    ({"first_observed_at": CLOSE.replace(tzinfo=None)}, "invalid_first_observation"),
    ({"expected_symbols": (A, A)}, "invalid_expected_a_share_scope"),
    ({"expected_symbols": None}, "invalid_expected_a_share_scope"),
    ({"holdings": None}, "invalid_position_list"),
    ({"expected_total_cny": D("70.01")}, "disclosed_total_mismatch"),
    ({"expected_total_cny": D("70.001")}, "invalid_disclosed_total"),
    ({"holdings": (FIRST.holdings[0],)*2}, "duplicate_position"),
    ({"holdings": (fund.Holding(A, D(0)),)}, "invalid_disclosed_value"),
    ({"holdings": (fund.Holding(A, 1.0),)}, "invalid_disclosed_value"),
    ({"holdings": (fund.Holding(A, D("NaN")),)}, "invalid_disclosed_value"),
    ({"holdings": (fund.Holding(A, D("20.001")),)}, "invalid_disclosed_value"),
    ({"holdings": (fund.Holding(B, D(70)),)}, "unexpected_position"),
])
def test_invalid_disclosure_evidence_never_reduces_the_portfolio_group(change, reason):
    _blocked(_observe([replace(FIRST, **change), SECOND]), reason)


def test_missing_members_list_precise_portfolio_and_symbols_without_filling_or_renormalizing():
    result = _observe([replace(FIRST, holdings=FIRST.holdings[:1])], CAPS[:1])
    gap = _blocked(result, "missing_disclosed_position")
    assert gap["symbol"] == DDD and gap["portfolio_id"] == P.portfolio_id
    assert _blocked(result, "missing_disclosure_at_close")["portfolio_id"] == R.portfolio_id
    assert {g["symbol"] for g in result["gaps"] if g["reason"] == "missing_valuation"} == {B, C}
    _blocked(_observe([FIRST, SECOND, FIRST]), "broken_revision_chain")
    _blocked(_observe([FIRST, SECOND, replace(FIRST, portfolio_id="class-A")]),
             "unexpected_disclosure")
    _blocked(_observe(caps=(*CAPS, CAPS[0])), "duplicate_valuation")
    _blocked(_observe(caps=(*CAPS, _valuation(DDD, 10))), "unexpected_valuation")


def test_latest_bad_correction_blocks_the_prior_valid_amounts_and_gaps_in_history():
    correction = _report(P, {A: 50, B: 20}, 2)
    for change, reason in (
        ({"expected_total_cny": D(0)}, "disclosed_total_mismatch"),
        ({"revision": 3}, "broken_revision_chain"),
        ({"source_name": "relabelled"}, "broken_revision_chain"),
        ({"first_observed_at": FIRST.first_observed_at, "published_at": FIRST.published_at},
         "broken_revision_chain"),
    ):
        _blocked(_observe([FIRST, SECOND, replace(correction, **change)]), reason)


@pytest.mark.parametrize("change,reason", [
    ({"trade_date": DAY-timedelta(days=1)}, "wrong_valuation_date"),
    ({"source_name": "unknown"}, "invalid_cap_source_version_or_currency"),
    ({"currency": "USD"}, "invalid_cap_source_version_or_currency"),
    ({"release_id": "other"}, "mixed_valuation_releases"),
    ({"observed_at": SETTLED-timedelta(microseconds=1)}, "invalid_cap_or_close_observation"),
    ({"close_observed_at": AUDIT+timedelta(microseconds=1)}, "invalid_cap_or_close_observation"),
    ({"close": D("2.001")}, "invalid_valuation_close"),
    ({"trusted_unadjusted_close": D("2.01")}, "valuation_close_mismatch"),
    ({"free_shares_a": D("10.1")}, "invalid_circulating_a_shares"),
    ({"free_shares_a": 10}, "invalid_circulating_a_shares"),
    ({"total_shares": D("9")}, "circulating_above_total_shares"),
    ({"float_market_cap": D(0)}, "invalid_float_market_cap"),
    ({"float_market_cap": D(200000)}, "float_market_cap_mismatch"),
])
def test_share_counts_are_whole_circulating_a_shares_and_matched_to_one_close(change, reason):
    _blocked(_observe(caps=(replace(CAPS[0], **change), *CAPS[1:])), reason)


@pytest.mark.parametrize("change,reason", [
    ({"trade_date": date(2025, 11, 1)}, "comparison_session"),
    ({"trade_date": Q}, "comparison_session"),
    ({"session_confirmed": False}, "comparison_session"),
    ({"quarter_end": date(2025, 9, 29)}, "quarter_end"),
    ({"portfolios": ()}, "portfolio"),
    ({"portfolios": (P, P)}, "portfolio"),
    ({"portfolios": (fund.Portfolio("missing", None),)}, "share_class"),
    ({"portfolios": (P, fund.Portfolio("different", ("class-C",)))}, "share_class"),
    ({"portfolios": (fund.Portfolio("duplicate", ("a", "a")),)}, "share_class"),
    ({"benchmark_symbols": (A, A, B)}, "benchmark_member"),
    ({"benchmark_symbols": ("510300.SH",)}, "benchmark_member"),
    ({"benchmark_symbols": ("AAPL",)}, "benchmark_member"),
])
def test_only_a_predefined_portfolio_group_and_distinct_stock_basket_are_accepted(change, reason):
    with pytest.raises(ValueError, match=reason):
        _observe(plan=replace(PLAN, **change))


def test_zero_denominator_and_unsettled_audit_are_not_estimable():
    _blocked(_observe([_report(P, {}), _report(R, {})]), "zero_disclosed_a_share_total")
    for when in (SETTLED-timedelta(microseconds=1), AUDIT.replace(tzinfo=None)):
        with pytest.raises(ValueError, match="unsettled"):
            _observe(when=when)


def test_aggregation_uses_exact_fen_and_only_rounds_the_final_difference():
    first = _report(P, {A: "1000000000000000.01", B: "1000000000000000"})
    second = _report(R, {C: "1000000000000000"})
    valuations = [_valuation(s, 10) for s in (A, B, C)]
    with localcontext(prec=3) as ctx:
        ctx.traps[Inexact] = True
        result = _observe([first, second], valuations)
        assert ctx.traps[Inexact]
    a = next(m for m in result["members"] if m["symbol"] == A)
    with localcontext(Context(prec=64)):
        assert a["overweight"] == D(2) / (3 * 300000000000000001)
    assert result["disclosed_total_cny"] == D("3000000000000000.01")


def test_a_portfolio_may_name_its_own_class_but_cannot_use_another_portfolios_class():
    other = fund.Portfolio("class-A", ("class-X",))
    with pytest.raises(ValueError, match="another_portfolios_share_class"):
        _observe([FIRST, _report(other, {A: 20})], plan=replace(PLAN, portfolios=(P, other)))
    owner = fund.Portfolio("class-A", ("class-A", "class-C"))
    valid = _observe([_report(owner, {A: 20, DDD: 50}), SECOND],
                     plan=replace(PLAN, portfolios=(owner, R)))
    assert valid["members"] == _observe()["members"]


def test_other_groups_or_quarters_first_seen_after_the_close_have_no_effect():
    late = replace(FIRST, first_observed_at=SETTLED)
    baseline = _observe()
    for unrelated in (
        replace(late, portfolio_id="unrelated"),
        replace(late, quarter_end=date(2025, 6, 30)),
        replace(late, portfolio_id=[]),
    ):
        assert _observe([unrelated, FIRST, SECOND]) == baseline


NY = ZoneInfo("America/New_York")
EARLIER = datetime(2025, 11, 2, 1, 30, tzinfo=NY, fold=0)
LATER = datetime(2025, 11, 2, 1, 15, tzinfo=NY, fold=1)


def test_dst_fold_checks_actual_cap_and_close_instants_and_latest_observation():
    assert LATER.astimezone(UTC) - EARLIER.astimezone(UTC) == timedelta(minutes=45)
    caps = [replace(c, observed_at=t, close_observed_at=t)
            for c, t in zip(CAPS, (EARLIER, LATER, SETTLED), strict=True)]
    gap = _blocked(_observe(caps=caps, when=EARLIER), "invalid_cap_or_close_observation")
    assert gap["symbol"] == B
    accepted = _observe(caps=caps, when=LATER)
    assert accepted["latest_valuation_observed_at"] == LATER.astimezone(UTC)
    assert accepted["latest_close_observed_at"] == LATER.astimezone(UTC)
    future = replace(_report(P, {A: 20}, 2), first_observed_at=LATER)
    assert _observe([FIRST, SECOND, future], when=EARLIER) == _observe(when=EARLIER)


def test_dst_fold_cannot_reverse_publication_or_revision_order():
    day = date(2025, 11, 3)
    plan = replace(PLAN, trade_date=day)
    settled = session_settle_at(day)
    caps = [replace(c, trade_date=day, observed_at=settled, close_observed_at=settled)
            for c in CAPS]
    impossible = replace(FIRST, published_at=LATER, first_observed_at=EARLIER)
    _blocked(_observe([impossible, SECOND], caps, plan, settled), "invalid_publication_time")
    first = replace(FIRST, published_at=EARLIER, first_observed_at=EARLIER)
    revision = replace(_report(P, {B: 70}, 2), published_at=LATER, first_observed_at=LATER)
    valid = _observe([first, revision, SECOND], caps, plan, settled)
    assert valid["status"] == "ok" and valid["disclosures"][1]["selected"]
    assert valid["disclosures"][1]["first_observed_at"] == LATER.astimezone(UTC)
    backwards = replace(FIRST, published_at=LATER, first_observed_at=LATER)
    older = replace(revision, published_at=EARLIER, first_observed_at=EARLIER)
    _blocked(_observe([backwards, older, SECOND], caps, plan, settled), "broken_revision_chain")


@pytest.mark.parametrize("invalid", [
    datetime(2026, 3, 8, 2, 30, tzinfo=NY),  # skipped by the spring forward
    datetime.min.replace(tzinfo=SHANGHAI), datetime.max.replace(tzinfo=UTC),
])
def test_impossible_or_unrepresentable_local_times_are_explicitly_rejected(invalid):
    with pytest.raises(ValueError, match="invalid_audit_time"):
        _observe(when=invalid)
    _blocked(_observe([replace(FIRST, published_at=invalid), SECOND]), "invalid_publication_time")
    _blocked(_observe([replace(FIRST, first_observed_at=invalid), SECOND]),
             "invalid_first_observation")
    _blocked(_observe(caps=(replace(CAPS[0], observed_at=invalid), *CAPS[1:])),
             "invalid_cap_or_close_observation")


@pytest.mark.parametrize("bad", [None, 123, [], {"not": "an identifier"}, " "])
def test_identifiers_are_checked_before_grouping(bad):
    position = replace(FIRST.holdings[0], symbol=bad)
    _blocked(_observe([replace(FIRST, holdings=(position,)), SECOND]), "invalid_position_symbol")
    _blocked(_observe(caps=(replace(CAPS[0], symbol=bad), *CAPS[1:])),
             "invalid_valuation_row_or_symbol")
    _blocked(_observe([replace(FIRST, portfolio_id=bad), SECOND]), "invalid_portfolio_id")


def test_missing_or_wrong_typed_records_fail_closed_before_field_access():
    _blocked(_observe([FIRST, SECOND, None]), "invalid_disclosure_row")
    _blocked(_observe(caps=[*CAPS, None]), "invalid_valuation_row_or_symbol")
    _blocked(_observe([replace(FIRST, holdings=(None,)), SECOND]), "invalid_position_list")
    for field in ("reports", "caps", "plan"):
        with pytest.raises(ValueError):
            _observe(**{field: None})
