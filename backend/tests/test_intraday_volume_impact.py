"""Synthetic ten-session contract. No market reader or collection dependency."""

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Context, Decimal as D, Inexact, localcontext
from itertools import product

import pytest

from app.utils.trading_session import SHANGHAI, session_settle_at
from scripts.ingest.price_volume_bounds import feasible_prints
from scripts.research import intraday_volume_impact as impact

DAYS = tuple(date(2025, 12, d) for d in (1, 2, 3, 4, 5, 8, 9, 10, 11, 12))
CUTOFF = datetime.combine(DAYS[-1], time(16), SHANGHAI)
FEED = dict(
    symbol="600001.SH", source_name="synthetic", price_segment="segment_a",
    adjust_type="none", quality_status="trusted", is_suspect=False, is_suspended=False,
)
FLAT = ("10", "10", 100, "10")


def _sample(profile):
    anchors, bars = [], []
    for i, day in enumerate(DAYS):
        rows = []
        for end in impact.interval_ends(day):
            opening, close, volume, average = profile[len(bars)]
            row = impact.MinuteBar(
                **FEED, end=end, observed_at=end, open=D(opening), high=max(D(opening), D(close)),
                low=min(D(opening), D(close)), close=D(close), volume_shares=D(volume),
                amount_cny=D(average)*volume,
            )
            rows.append(row)
            bars.append(row)
        anchors.append(impact.DailyAnchor(
            **FEED, trade_date=day, previous_trade_date=DAYS[i-1] if i else None,
            observed_at=session_settle_at(day), open=rows[0].open, close=rows[-1].close,
            high=max(r.high for r in rows), low=min(r.low for r in rows),
            volume_shares=sum(r.volume_shares for r in rows),
            amount_cny=sum(r.amount_cny for r in rows),
        ))
    return dict(sessions=DAYS, bars=bars, anchors=anchors, as_of=CUTOFF)


@pytest.fixture
def sample():
    return _sample(
        [("10", "14", 100, "13")]*48
        + [("20", "22", 100, "21")]*48
        + [("10", "9", 100, "9.2")]*48
        + [FLAT]*336
    )


def test_shanghai_calendar_grid_contains_two_24_interval_blocks():
    ends = impact.interval_ends(DAYS[0])
    assert impact.SESSION_COUNT == 10
    assert impact.BARS_PER_SESSION == len(ends) == len(set(ends)) == 48
    assert [ends[i].time() for i in (0, 23, 24, 47)] == [
        time(9, 35), time(11, 30), time(13, 5), time(15),
    ]
    assert all(d.date() == DAYS[0] and d.tzinfo.key == "Asia/Shanghai" for d in ends)
    assert all((b-a) == timedelta(minutes=5) for block in (ends[:24], ends[24:])
               for a, b in zip(block[:-1], block[1:], strict=True))
    with pytest.raises(ValueError, match="trade_date"):
        impact.interval_ends(CUTOFF)


def test_opposite_signed_changes_at_different_prices_share_one_proportional_cutoff(sample):
    with localcontext(prec=4) as context:
        context.traps[Inexact] = True
        result = impact.diagnose(**sample)
        assert context.traps[Inexact]
    assert result["research_only"] and not result["execution_eligible"]
    assert not result["participant_identity_inferred"] and not result["pit_verified"]
    assert result["status"] == "ok" and result["distinct_scores"] == 3
    assert result["total_shares"] == 48_000 and result["high_impact_shares"] == D(9600)
    assert result["boundary"] == {
        "squared_impact": D("0.0001"), "shares_above_group": 4800, "shares_in_group": 9600,
        "weight": D("0.5"), "numerator": 1, "denominator": 2,
    }
    assert result["all_vwap_cny"] == D("11.32")
    assert result["high_impact_vwap_cny"] == D("14.05")
    with localcontext(Context(prec=48)):
        assert result["high_impact_to_all_vwap"] == D(1405) / 1132
    reverse_ties = _sample(
        [("10", "14", 100, "13")]*48
        + [("10", "9", 100, "9.2")]*48
        + [("20", "22", 100, "21")]*48
        + [FLAT]*336
    )
    assert impact.diagnose(**reverse_ties) == result


def test_volume_normalization_beats_return_size_and_interpolates_fractional_shares():
    # The 5% small bar outranks the 100% large bar by squared return per share.
    data = _sample([
        ("10", "20", 200_000, "19"), ("10", "10.5", 100, "10.2"), ("10", "10", 101, "10"),
    ] + [FLAT]*477)
    result = impact.diagnose(**data)
    assert result["total_shares"] == 247_901 and result["high_impact_shares"] == D("49580.2")
    assert result["boundary"]["shares_above_group"] == 100
    assert result["boundary"]["weight"] == D("0.247401")
    with localcontext(Context(prec=48)):
        assert result["high_impact_vwap_cny"] == (D(1020) + D("49480.2")*19) / D("49580.2")


def test_exact_boundary_does_not_include_any_lower_ranked_shares():
    result = impact.diagnose(**_sample([("10", "12", 100, "11.5")]*96 + [FLAT]*384))
    assert result["boundary"]["weight"] == 1
    assert result["boundary"]["shares_in_group"] == 9600
    assert result["high_impact_vwap_cny"] == D("11.5")


def test_one_third_of_a_tied_group_uses_unrounded_weight_in_the_price_calculation():
    profile = [("10", "14", 100, "13")]*48 + [("20", "22", 100, "21")]*144 + [FLAT]*288
    result = impact.diagnose(**_sample(profile))
    assert (result["boundary"]["numerator"], result["boundary"]["denominator"]) == (1, 3)
    assert result["high_impact_vwap_cny"] == 17


@pytest.mark.parametrize("bars", [
    [FLAT]*480,
    [("10", "11", 100, "10.2"), ("10", "8", 400, "9.8")]*240,
])
def test_equal_scores_have_no_segregated_price_or_conclusion(bars):
    result = impact.diagnose(**_sample(bars))
    assert result["status"] == "indistinguishable_impact" and result["distinct_scores"] == 1
    assert result["all_vwap_cny"] > 0
    assert result["boundary"] is result["high_impact_shares"] is None
    assert result["high_impact_vwap_cny"] is result["high_impact_to_all_vwap"] is None


@pytest.mark.parametrize("when", [
    CUTOFF.replace(tzinfo=None), CUTOFF.astimezone(UTC), CUTOFF.replace(hour=15, minute=29),
    CUTOFF - timedelta(days=1),
])
def test_explicit_audit_time_cannot_precede_final_shanghai_settlement(sample, when):
    sample["as_of"] = when
    with pytest.raises(ValueError, match="unsettled"):
        impact.diagnose(**sample)


def test_separate_providers_and_post_window_review_do_not_imply_historical_visibility(sample):
    sample["anchors"] = [
        replace(r, source_name="daily_provider") for r in sample["anchors"]
    ]
    sample["as_of"] = session_settle_at(DAYS[-1])
    on_time = impact.diagnose(**sample)
    assert on_time["minute_source_name"] == "synthetic"
    assert on_time["anchor_source_name"] == "daily_provider"
    assert on_time["latest_observed_at"].time() == time(15, 30)
    assert not on_time["observed_after_window"] and not on_time["pit_verified"]
    sample["as_of"] = CUTOFF + timedelta(days=18)
    assert not impact.diagnose(**sample)["observed_after_window"]
    first = sample["bars"][0]
    sample["bars"][0] = replace(first, observed_at=sample["as_of"])
    reviewed = impact.diagnose(**sample)
    assert reviewed["observed_after_window"] and not reviewed["pit_verified"]
    assert reviewed["end"] == DAYS[-1] and reviewed["as_of"] == reviewed["latest_observed_at"]
    assert reviewed["high_impact_to_all_vwap"] == on_time["high_impact_to_all_vwap"]
    sample["as_of"] -= timedelta(microseconds=1)
    with pytest.raises(ValueError, match="observation_outside_window"):
        impact.diagnose(**sample)


@pytest.mark.parametrize("i", [0, 5, 9])
def test_each_anchor_requires_its_own_1530_import_even_when_audited_later(sample, i):
    sample["as_of"] += timedelta(days=30)
    anchor = sample["anchors"][i]
    assert anchor.observed_at == datetime.combine(DAYS[i], time(15, 30), SHANGHAI)
    assert impact.diagnose(**sample)["status"] == "ok"
    premature = datetime.combine(DAYS[i], time(15, 29, 59, 999999), SHANGHAI)
    sample["anchors"][i] = replace(anchor, observed_at=premature)
    with pytest.raises(ValueError, match="observation_outside_window"):
        impact.diagnose(**sample)


def test_feasible_prints_matches_every_small_whole_fen_price_sequence():
    levels = (1, 2, 3)
    for shares in range(1, 6):
        possibilities = {
            (ticks[0], max(ticks), min(ticks), ticks[-1], shares, sum(ticks))
            for ticks in product(levels, repeat=shares)
        }
        for prices in product(levels, repeat=4):
            for amount in range(1, 3*shares+2):
                fields = (*prices, shares, amount)
                assert feasible_prints(*fields) is (fields in possibilities)


@pytest.mark.parametrize("invalid", [True, None, 1.0, D(1), 0, -1])
def test_feasibility_requires_positive_integers_for_every_field(invalid):
    for i in range(6):
        fields = [1] * 6
        fields[i] = invalid
        assert not feasible_prints(*fields)


@pytest.mark.parametrize("symbol", ["600001.SH", "000001.SZ"])
@pytest.mark.parametrize("key", ["anchors", "bars"])
def test_both_mainland_stock_feeds_require_whole_fen_prices(sample, symbol, key):
    for stream in ("bars", "anchors"):
        sample[stream] = [replace(r, symbol=symbol) for r in sample[stream]]
    assert impact.diagnose(**sample)["symbol"] == symbol
    sample[key][0] = replace(sample[key][0], high=D("14.001"))
    with pytest.raises(ValueError, match="fractional_price_tick"):
        impact.diagnose(**sample)


@pytest.mark.parametrize("change", [
    {"symbol": "000300.SH"}, {"symbol": "510300.SH"}, {"symbol": "920001.BJ"},
    {"source_name": " "}, {"price_segment": ""},
])
def test_consistently_invalid_identity_is_still_rejected(sample, change):
    for stream in ("bars", "anchors"):
        sample[stream] = [replace(r, **change) for r in sample[stream]]
    with pytest.raises(ValueError, match="invalid_identity"):
        impact.diagnose(**sample)


@pytest.mark.parametrize("calendar", [
    DAYS[:-1], DAYS[::-1], (*DAYS[:5], *DAYS[4:-1]),
    (*DAYS[:4], date(2025, 12, 6), *DAYS[5:]),
])
def test_market_calendar_cannot_be_short_unsorted_duplicate_or_weekend(sample, calendar):
    sample["sessions"] = calendar
    with pytest.raises(ValueError, match="exchange_sessions"):
        impact.diagnose(**sample)


def test_observed_session_cannot_skip_its_known_predecessor(sample):
    sample["anchors"][5] = replace(sample["anchors"][5], previous_trade_date=DAYS[3])
    with pytest.raises(ValueError, match="session_or_predecessor"):
        impact.diagnose(**sample)


@pytest.mark.parametrize("error", [
    "missing_interval", "duplicate_interval", "lunch", "out_of_order", "future", "wrong_zone",
    "naive", "missing_anchor", "wrong_day",
])
def test_exact_grid_rejects_holes_duplicates_wrong_day_wrong_zone_and_extra_rows(sample, error):
    bars, anchors = sample["bars"], sample["anchors"]
    if error == "missing_interval":
        bars.pop(20)
    elif error == "duplicate_interval":
        bars[22] = bars[21]
    elif error == "out_of_order":
        bars[19], bars[20] = bars[20], bars[19]
    elif error == "lunch":
        bars[24] = replace(bars[24], end=bars[24].end.replace(hour=13, minute=0))
    elif error == "future":
        bars.append(replace(bars[-1], end=bars[-1].end + timedelta(days=1)))
    elif error == "wrong_zone":
        bars[-1] = replace(bars[-1], end=bars[-1].end.astimezone(UTC))
    elif error == "naive":
        bars[0] = replace(bars[0], end=bars[0].end.replace(tzinfo=None))
    elif error == "missing_anchor":
        anchors.pop(4)
    else:
        anchors[5] = replace(anchors[5], trade_date=DAYS[4])
    with pytest.raises(ValueError):
        impact.diagnose(**sample)


@pytest.mark.parametrize("key", ["anchors", "bars"])
@pytest.mark.parametrize("change", [
    {"is_suspended": True}, {"is_suspect": True}, {"quality_status": "manual_fixed"},
    {"source_name": "other"}, {"price_segment": "segment_b"}, {"symbol": "600002.SH"},
    {"adjust_type": "qfq"}, {"observed_at": CUTOFF + timedelta(microseconds=1)},
    {"observed_at": CUTOFF - timedelta(days=30)}, {"observed_at": CUTOFF.replace(tzinfo=None)},
])
def test_every_interval_and_anchor_needs_one_source_scale_and_visible_trusted_observation(
    sample, key, change,
):
    sample[key][-1] = replace(sample[key][-1], **change)
    with pytest.raises(ValueError):
        impact.diagnose(**sample)


@pytest.mark.parametrize("change", [
    {"volume_shares": D("0.9")}, {"volume_shares": D(0)}, {"volume_shares": 100},
    {"amount_cny": D("1000.001")}, {"amount_cny": D("Infinity")}, {"amount_cny": D(-1)},
    {"open": D("0.00001")}, {"low": D("NaN")}, {"close": 10.0}, {"high": D(9)},
    {"high": D(11), "low": D(9), "amount_cny": D(900)},
    {"volume_shares": D(1), "amount_cny": D(10), "high": D(11)},
])
def test_price_volume_and_amount_are_positive_exact_and_possible(sample, change):
    sample["bars"][-1] = replace(sample["bars"][-1], **change)
    with pytest.raises(ValueError, match="invalid|fractional|inconsistent"):
        impact.diagnose(**sample)


@pytest.mark.parametrize("key,value", [
    ("open", D(11)), ("high", D(15)), ("low", D(9)), ("close", D(13)),
    ("amount_cny", D("62400.01")), ("volume_shares", D(4801)),
])
def test_every_daily_field_must_reconcile_exactly(sample, key, value):
    sample["anchors"][0] = replace(sample["anchors"][0], **{key: value})
    with pytest.raises(ValueError, match="daily_anchor_mismatch"):
        impact.diagnose(**sample)
