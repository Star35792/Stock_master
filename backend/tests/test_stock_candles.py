from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D, Inexact, localcontext

import pytest

from scripts.research.stock_candles import Candle, measurements
from scripts.research.stock_path_indicators import Distribution, Observation


def bar(i, close=100, opening=100, high=103, low=99, *, actions=()):
    row = Observation(
        date(2025, 1, 1)+timedelta(days=i), D(close), D(10), D(1000), distributions=actions,
    )
    return Candle(row, D(opening), D(high), D(low))


def window(n=25):
    return [bar(i) for i in range(n)]


def test_candle_lengths_and_williams_distances_are_distinct():
    up, down = bar(0, 102, 100), bar(1, 100, 102)
    first = measurements([up])["today"]
    other = measurements([down])["today"]
    assert first["upper"] == other["upper"] == 1
    assert first["lower"] == other["lower"] == 1
    assert first["high_minus_close"] == other["close_minus_low"] == 1
    assert first["close_minus_low"] == other["high_minus_close"] == 3
    assert D(first["amplitude"]) == D("0.0404040404040404040404040")


def test_normalize_against_five_strictly_prior_lengths_and_require_twenty_ratios():
    rows = window()
    rows[-1] = bar(24, high=106)
    expected = measurements(rows)
    upper = expected["normalized_shadows"]["upper"]
    assert upper["current"] == "2"
    assert upper["mean_20"] == "1.05"
    assert abs(D(upper["sample_std_20"]) - D("0.05").sqrt()) < D("1e-23")
    assert upper["consecutive_ratios"] == 20
    for length in (1, 5, 6, 24):
        shadow = measurements(rows[-length:])["normalized_shadows"]["upper"]
        assert (shadow["current"] == "2") == (length >= 6)
        assert shadow["mean_20"] is None and shadow["sample_std_20"] is None
    with localcontext(prec=4) as context:
        context.traps[Inexact] = True
        assert measurements(rows) == expected


def test_zero_prior_scale_is_local_and_a_zero_today_can_be_real():
    rows = window()
    for i in range(19, 24):
        rows[i] = bar(i, high=100)
    cols = measurements(rows)["normalized_shadows"]
    upper, lower = cols["upper"], cols["lower"]
    assert upper["current"] is None and upper["zero_scale_dates"] == [rows[-1].row.day]
    assert lower["current"] == lower["mean_20"] == "1"
    assert lower["sample_std_20"] == "0"
    assert measurements(rows[:-1])["normalized_shadows"]["upper"]["current"] == "0"
    rows = [bar(i, high=100 if i < 5 else 103) for i in range(25)]
    after = measurements(rows)["normalized_shadows"]["upper"]
    assert after["consecutive_ratios"] == 19 and after["mean_20"] is None
    assert after["current"] == "1" and after["zero_scale_dates"] == [rows[5].row.day]


def ranked():
    # Close ranks 1..20 with low=100 and amplitude i/100. One unit above close.
    return [bar(i, 99+i, 100, 100+i, 100) for i in range(1, 21)]


def test_amplitude_group_means_use_only_selected_days_and_no_direction_claim():
    rows = ranked()
    data = measurements(rows)["amplitude_20"]
    assert data["mean"] == "0.105" and data["tail_sessions"] == 4
    assert data["high"] == "0.185" and data["low"] == "0.025"
    assert data["high_minus_low"] == "0.16"
    assert measurements(rows[1:])["amplitude_20"]["mean"] is None
    flat = measurements(window())["amplitude_20"]
    assert flat["high_minus_low"] is None and flat["blocker"] == "overlapping_price_groups"


def test_boundary_ties_share_mass_without_order_bias():
    rows = ranked()
    rows[4] = bar(5, 103, 100, 110, 100)
    rows[15] = bar(16, 116, 100, 126, 100)
    result = measurements(rows)["amplitude_20"]
    assert result["ties_low"] == result["ties_high"] == 2
    # (1+2+3+(4+10)/2)/400 and (20+19+18+(17+26)/2)/400
    assert result["low"] == "0.0325" and result["high"] == "0.19625"
    rows[3] = bar(4, 103, 100, 110, 100)
    rows[4] = bar(5, 103, 100, 104, 100)
    assert measurements(rows)["amplitude_20"] == result


def test_corporate_action_adjusts_price_groups_and_comparison_of_absolute_lengths():
    rows = window(5) + [bar(i, 100+i, 100+i, 103+i, 99+i) for i in range(5, 25)]
    before = measurements(rows)
    rebased = rows[:14]
    for i in range(14, 25):
        event = Distribution("bonus_share", bonus=D(1), source="evidence")
        obj = rows[i]
        rebased.append(Candle(
            replace(obj.row, close=obj.row.close/2, distributions=(event,) if i == 14 else ()),
            obj.open/2, obj.high/2, obj.low/2,
        ))
    after = measurements(rebased)
    assert after["status"] == before["status"] == "ok"
    assert after["amplitude_20"] == before["amplitude_20"]
    assert after["normalized_shadows"] == before["normalized_shadows"]
    assert after["today"]["upper"] * 2 == before["today"]["upper"]
    rebased[14] = rebased[14]._replace(row=replace(rebased[14].row, distributions=(event, event)))
    invalid = measurements(rebased)
    assert invalid["comparable_prices"] == 11 and invalid["contiguous_prices"] == 25
    assert invalid["amplitude_20"]["mean"] == before["amplitude_20"]["mean"]
    assert invalid["amplitude_20"]["blocker"] == "incomparable_closes"
    assert invalid["normalized_shadows"]["lower"]["mean_20"] is None
    assert invalid["gaps"] == {"ambiguous_distribution": [rebased[14].row.day]}


def test_one_price_observation_does_not_imply_a_limit_or_disappear():
    rows = ranked()
    rows[0] = bar(1, 100, 100, 100, 100)
    result = measurements(rows)
    assert result["one_price_dates"] == [rows[0].row.day]
    assert result["amplitude_20"]["mean"] == "0.1045"
    assert result["amplitude_20"]["blocker"] == "one_price_session"
    assert result["amplitude_20"]["high_minus_low"] is None


@pytest.mark.parametrize("fault", [
    {"high": None}, {"low": 0.0}, {"high": D("NaN")}, {"low": D("-1")},
    {"high": D("101.12345")}, {"open": D(109)}, {"high": D(99)},
])
def test_missing_or_bad_ohlc_never_bridges_a_calendar_gap(fault):
    rows = window()
    rows[12] = rows[12]._replace(**fault)
    result = measurements(rows)
    assert result["contiguous_prices"] == result["comparable_prices"] == 12
    assert result["amplitude_20"]["mean"] is None
    assert result["normalized_shadows"]["upper"]["consecutive_ratios"] == 7
    assert measurements(rows[:13])["status"] == "blocked"
    assert measurements(rows[:13])["today"] is None


@pytest.mark.parametrize("fault", [
    {"amount": D(0)}, {"volume": D(-1)}, {"close": float("nan")}, {"blocked": "suspended"},
])
def test_bad_last_session_never_reports_yesterday(fault):
    rows = window()
    rows[-1] = rows[-1]._replace(row=replace(rows[-1].row, **fault))
    data = measurements(rows)
    assert data["status"] == "blocked" and data["today"] is None
    assert data["normalized_shadows"]["lower"]["current"] is None


@pytest.mark.parametrize("rows", [[], window(26), [bar(1), bar(1)], [bar(1), bar(0)]])
def test_order_and_bounds(rows):
    with pytest.raises(ValueError, match="ascending"):
        measurements(rows)
