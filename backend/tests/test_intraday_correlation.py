"""Synthetic, independently reconciled five-minute data. No archive or database."""

from dataclasses import replace
from datetime import UTC, date, timedelta
from decimal import Context, Decimal as D, Inexact, localcontext

import pytest

from app.utils.trading_session import session_settle_at
from scripts.research import intraday_correlation as cv, intraday_volume_impact as impact

DAYS = tuple(date(2025, 12, i) for i in range(1, 27) if date(2025, 12, i).weekday() < 5)
SCOPE = dict(
    symbol="600001.SH", adjust_type="none", quality_status="trusted",
    is_suspended=False, is_suspect=False, price_segment="continuous",
)


def _sample(modes):
    bars, anchors = [], []
    for n, (day, mode) in enumerate(zip(DAYS, modes, strict=True)):
        rows = []
        for i, end in enumerate(impact.interval_ends(day)):
            # Every bar is flat. Intrabar returns have zero variance, but the
            # series of closes can be positively or negatively correlated.
            level = 1000 + i
            shares = 100 + i
            if mode == "negative":
                shares = 147 - i
            elif mode == "orthogonal":
                shares = 100 + (2*i - 47)**2
            elif mode == "scaled":
                level = 9_000_000_000_000_000 + (i % 2) * (n+1)
                shares = 10 + (i % 4 == 3) * (n+1)
            if mode in ("constant_price", "flat"):
                level = 1000
            if mode in ("constant_volume", "flat"):
                shares = 100
            price = D(level).scaleb(-2)
            rows.append(impact.MinuteBar(
                **SCOPE, source_name="minute", observed_at=end, end=end,
                open=price, high=price, low=price, close=price, volume_shares=D(shares),
                amount_cny=price*shares,
            ))
        bars.extend(rows)
        anchors.append(impact.DailyAnchor(
            **SCOPE, source_name="daily", trade_date=day,
            previous_trade_date=DAYS[n-1] if n else None, observed_at=session_settle_at(day),
            open=rows[0].open, high=max(r.high for r in rows), low=min(r.low for r in rows),
            close=rows[-1].close, volume_shares=sum(r.volume_shares for r in rows),
            amount_cny=sum(r.amount_cny for r in rows),
        ))
    return dict(sessions=DAYS, bars=bars, anchors=anchors, as_of=session_settle_at(DAYS[-1]))


def test_20_complete_days_mean_sample_std_intercept_slope_and_metadata():
    data = _sample(["negative"]*5 + ["orthogonal"]*5 + ["positive"]*10)
    with localcontext(prec=4) as ctx:
        ctx.traps[Inexact] = True
        result = cv.diagnose(**data)
        assert ctx.traps[Inexact]
    assert cv.SESSION_COUNT == result["required_sessions"] == 20
    assert result["frequency_minutes"] == 5 and result["intervals_per_day"] == 48
    assert result["status"] == "ok" and result["degenerate_dates"] == []
    assert result["sample_ddof"] == 1 and result["trend_with_intercept"]
    assert result["inputs"] == ("close", "volume_shares")
    assert result["minute_source_name"] == "minute" and result["anchor_source_name"] == "daily"
    assert result["research_only"] and result["diagnostic_only"]
    assert not any(result[key] for key in (
        "pit_verified", "neutralized", "complete_cpv", "execution_eligible",
        "observed_after_window",
    ))
    assert [row["trade_date"] for row in result["daily"]] == list(DAYS)
    assert [row["pearson"] for row in result["daily"]] == [-1]*5 + [0]*5 + [1]*10
    assert all(type(row["pearson"]) is D for row in result["daily"])
    assert result["mean"] == D("0.25")
    with localcontext(Context(prec=48)):
        assert result["sample_std"] == (D(55) / 76).sqrt()
        assert result["slope_per_session"] == D(5) / 38


def test_shifts_and_scales_with_near_maximum_prices_leave_exact_centered_moments():
    result = cv.diagnose(**_sample(["scaled"]*20))
    with localcontext(Context(prec=60)):
        assert abs(result["mean"] - 1/D(3).sqrt()) < D("1e-48")
    assert result["sample_std"] == result["slope_per_session"] == D(0)
    assert result["status"] == "ok"


def test_degenerate_days_remain_in_position_and_disable_all_window_statistics():
    modes = ["positive"]*20
    modes[0], modes[8], modes[-1] = "constant_price", "constant_volume", "flat"
    result = cv.diagnose(**_sample(modes))
    assert result["status"] == "blocked"
    assert result["degenerate_dates"] == [DAYS[0], DAYS[8], DAYS[-1]]
    assert result["mean"] is result["sample_std"] is result["slope_per_session"] is None
    rows = result["daily"]
    assert len(rows) == 20 and rows[1]["pearson"] == 1 and rows[9]["pearson"] == 1
    assert rows[0]["zero_variance_fields"] == ["close"]
    assert rows[8]["zero_variance_fields"] == ["volume_shares"]
    assert rows[19]["zero_variance_fields"] == ["close", "volume_shares"]
    assert rows[0]["pearson"] is rows[8]["pearson"] is rows[19]["pearson"] is None


def test_windows_are_fixed_and_ten_day_impact_contract_remains_separate():
    data = _sample(["positive"]*20)
    with pytest.raises(ValueError, match="invalid_exchange_sessions"):
        impact.diagnose(**data)
    short = dict(data, bars=data["bars"][-480:], anchors=data["anchors"][-10:], sessions=DAYS[-10:])
    with pytest.raises(ValueError, match="invalid_exchange_sessions"):
        cv.diagnose(**short)
    original = impact.diagnose(**short)
    assert original["version"] == "intraday_volume_impact_v1"
    assert original["status"] == "indistinguishable_impact"
    assert original["high_impact_to_all_vwap"] is None and "daily" not in original


def test_late_capture_requires_later_audit_time_and_remains_retrospective():
    data = _sample(["positive"]*20)
    later = data["as_of"] + timedelta(days=7)
    data["bars"][20] = replace(data["bars"][20], observed_at=later)
    with pytest.raises(ValueError, match="observation_outside_window"):
        cv.diagnose(**data)
    result = cv.diagnose(**dict(data, as_of=later))
    assert result["observed_after_window"] and result["latest_observed_at"] == later
    assert not result["pit_verified"] and result["end"] == DAYS[-1]


@pytest.mark.parametrize("stream,i,change,reason", [
    ("bars", 4, {"is_suspended": True}, "untrusted"),
    ("bars", 958, {"source_name": "other"}, "mixed_symbol"),
    ("bars", 500, {"price_segment": "ex_date"}, "mixed_symbol"),
    ("bars", 55, {"volume_shares": D("100.5")}, "fractional"),
    ("bars", 1, {"end": impact.interval_ends(DAYS[0])[0]}, "interval_end"),
    ("bars", 900, {"close": 1.0}, "invalid_decimal"),
    ("anchors", 4, {"quality_status": "suspect"}, "untrusted"),
    ("anchors", 11, {"amount_cny": D("57000")}, "daily_anchor|inconsistent_price"),
    ("anchors", 7, {"previous_trade_date": DAYS[4]}, "predecessor"),
    ("anchors", 18, {"observed_at": session_settle_at(DAYS[18])-timedelta(microseconds=1)},
     "observation_outside_window"),
])
def test_twenty_day_path_uses_the_full_shared_validation(stream, i, change, reason):
    data = _sample(["positive"]*20)
    data[stream][i] = replace(data[stream][i], **change)
    with pytest.raises(ValueError, match=reason):
        cv.diagnose(**data)


def test_missing_day_interval_anchor_and_unsettled_or_wrong_zone():
    data = _sample(["positive"]*20)
    for key in ("sessions", "bars", "anchors"):
        with pytest.raises(ValueError):
            cv.diagnose(**{**data, key: data[key][1:]})
    for when in (data["as_of"].astimezone(UTC), data["as_of"] - timedelta(microseconds=1)):
        with pytest.raises(ValueError, match="unsettled"):
            cv.diagnose(**dict(data, as_of=when))
