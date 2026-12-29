"""Synthetic five-minute bars, an independent calendar and exact daily totals."""

from collections import deque
from dataclasses import replace
from datetime import UTC, date, time, timedelta
from decimal import Context, Decimal as D, Inexact, localcontext
from fractions import Fraction

import pytest

from app.utils.trading_session import session_settle_at
from scripts.research import (
    intraday_correlation as correlation,
    intraday_noise as noise,
    intraday_volume_impact as impact,
)

DAYS = tuple(date(2025, 12, i) for i in range(1, 20) if date(2025, 12, i).weekday() < 5)
CUTOFF = session_settle_at(DAYS[-1])
IDENTITY = dict(
    adjust_type="none", quality_status="trusted", is_suspect=False, is_suspended=False,
    price_segment="unbroken",
)


def _sample(changes=None, *, symbol="600001.SH", days=DAYS):
    changes = changes or {}
    anchors, bars = [], []
    for n, day in enumerate(days):
        rows = []
        for j, end in enumerate(impact.interval_ends(day)):
            # Integer fen. By default one share prints at the open, the rest at the close.
            opening, close, shares, *amount = changes.get((n, j), (1000, 1000, 100))
            total = amount[0] if amount else opening + (shares-1) * close
            a, b = D(opening).scaleb(-2), D(close).scaleb(-2)
            rows.append(impact.MinuteBar(
                **IDENTITY, symbol=symbol, source_name="synthetic_minutes",
                observed_at=end, end=end,
                open=a, close=b, low=min(a, b), high=max(a, b), volume_shares=D(shares),
                amount_cny=D(total).scaleb(-2),
            ))
        bars.extend(rows)
        anchors.append(impact.DailyAnchor(
            **IDENTITY, symbol=symbol, source_name="synthetic_daily", trade_date=day,
            previous_trade_date=days[n-1] if n else None, observed_at=session_settle_at(day),
            open=rows[0].open, close=rows[-1].close, high=max(r.high for r in rows),
            low=min(r.low for r in rows), volume_shares=sum(r.volume_shares for r in rows),
            amount_cny=sum(r.amount_cny for r in rows),
        ))
    return dict(sessions=days, bars=bars, anchors=anchors, as_of=session_settle_at(days[-1]))


def test_sequences_without_slice_support_retain_the_same_evidence():
    inputs = _sample()
    expected = noise.diagnose(**inputs)
    for key in ("bars", "anchors", "sessions"):
        inputs[key] = deque(inputs[key])
    assert noise.diagnose(**inputs) == expected


def test_same_bucket_uses_each_prior_session_open_and_gap_adjusted_edges():
    changes = {}
    for n in range(14):
        # Opposite signs at different price scales yield the same absolute moves.
        changes[n, 0] = (1000, 1100, 100) if n % 2 else (2000, 1800, 100)
        changes[n, 23] = (1000, 800 if n % 2 else 2400, 100)
        changes[n, 24] = (1000, 1050 if n % 2 else 1900, 100)
    changes.update({
        (14, 0): (1200, 1320, 100),
        (14, 23): (1200, 800, 100),
        (14, 24): (1000, 1261, 100),
    })
    result = noise.diagnose(**_sample(changes))
    assert result["status"] == "ok" and result["blocked_intervals"] == []
    assert result["open_cny"] == 12 and result["prior_close_cny"] == 10
    rows = result["intervals"]
    assert len(rows) == result["intervals_per_day"] == 48
    assert tuple(row["end"] for row in rows) == impact.interval_ends(DAYS[-1])
    assert [rows[i]["end"].time() for i in (0, 23, 24, 47)] == [
        time(9, 35), time(11, 30), time(13, 5), time(15),
    ]
    for i, width, low, high, relation in (
        (0, "0.1", "9", "13.2", "at_upper"),
        (23, "0.2", "8", "14.4", "at_lower"),
        (24, "0.05", "9.5", "12.6", "above_upper"),
    ):
        assert rows[i]["mean_absolute_move"] == D(width)
        assert rows[i]["lower_cny"] == D(low) and rows[i]["upper_cny"] == D(high)
        assert rows[i]["position"] == relation


def test_gap_down_and_nonintegral_width_remain_exact_at_both_boundaries():
    changes = {(i, j): (300, 400, 100) for i in range(14) for j in range(3)}
    changes[13, 47] = (600, 600, 100)
    changes[14, 0] = (300, 800, 100)
    changes[14, 1] = (300, 200, 100)
    changes[14, 2] = (300, 199, 100)
    data = _sample(changes, symbol="000001.SZ")
    with localcontext(prec=3) as ctx:
        ctx.traps[Inexact] = True
        result = noise.diagnose(**data)
        assert ctx.traps[Inexact]
    assert result == noise.diagnose(**data)
    early = result["intervals"][:3]
    assert [v["position"] for v in early] == ["at_upper", "at_lower", "below_lower"]
    for v in early:
        assert (v["move_numerator"], v["move_denominator"]) == (1, 3)
        assert v["upper_cny"] == 8 and v["lower_cny"] == 2
        with localcontext(Context(prec=48)):
            assert v["mean_absolute_move"] == D(1)/3


@pytest.mark.parametrize("sign,relation", [(1, "inside"), (-1, "above_upper")])
def test_sub_display_difference_does_not_turn_a_strict_comparison_into_a_tie(sign, relation):
    # The third finite difference of 1/n is 6/(n*(n+1)*(n+2)*(n+3)).
    # A signed perturbation smaller than the 48-digit display precision survives.
    changes = {(i, 0): (1000, 1500, 100) for i in range(14)}
    n = 10**14
    for i, k in enumerate((1, -3, 3, -1)):
        changes[i, 0] = (2*(n+i), 3*(n+i) + sign*k, 10)
    changes[14, 0] = (1000, 1500, 100)
    row = noise.diagnose(**_sample(changes))["intervals"][0]
    exact = Fraction(row["move_numerator"], row["move_denominator"])
    assert exact == Fraction(1, 2) + Fraction(3*sign, 14*n*(n+1)*(n+2)*(n+3))
    assert row["upper_cny"] == row["close_cny"] == 15
    assert row["position"] == relation


def test_flat_history_does_not_let_the_target_or_later_bars_move_estimated_widths():
    flat = noise.diagnose(**_sample())
    assert all(row["position"] == "at_both" for row in flat["intervals"])
    assert all(row["lower_cny"] == row["upper_cny"] == 10 for row in flat["intervals"])
    changes = {(14, 24): (1000, 999, 5), (14, 47): (1000, 1200, 5)}
    modified = noise.diagnose(**_sample(changes))
    assert modified["inputs_sha256"] != flat["inputs_sha256"]
    assert modified["intervals"][:24] == flat["intervals"][:24]
    assert modified["intervals"][24]["position"] == "below_lower"
    assert modified["intervals"][-1]["position"] == "above_upper"
    assert all(row["mean_absolute_move"] == 0 for row in modified["intervals"])


def test_zero_historical_moves_keep_the_overnight_gap_when_open_differs_from_prior_close():
    changes = {(14, 0): (1200, 1200, 100), (14, 1): (1200, 1100, 100)}
    first, second, third, *_ = noise.diagnose(**_sample(changes))["intervals"]
    assert first["mean_absolute_move"] == 0
    assert first["upper_cny"] == 12 and first["lower_cny"] == 10
    assert first["position"] == "at_upper"
    assert second["position"] == "inside" and third["position"] == "at_lower"


def test_exact_and_negative_lower_bounds_are_locally_blocked_without_clipping():
    # A single large historical move yields width just below, at and above one.
    changes = {(0, j): (1000, 14999+j, 2) for j in range(3)}
    result = noise.diagnose(**_sample(changes))
    first, second, third, fourth = result["intervals"][:4]
    assert result["status"] == "partial" and result["blocked_intervals"] == [
        second["end"], third["end"],
    ]
    assert 0 < first["lower_cny"] < D("0.01") and first["position"] == "inside"
    assert second["mean_absolute_move"] == 1 < third["mean_absolute_move"]
    for row in (second, third):
        assert row["status"] == "blocked" and row["reason"] == "nonpositive_lower_bound"
        assert row["lower_cny"] is row["upper_cny"] is row["position"] is None
        assert row["cumulative_vwap_cny"] == 10
    assert fourth["position"] == "at_both"
    result = noise.diagnose(**_sample({(0, j): (1000, 15000, 2) for j in range(48)}))
    assert result["status"] == "blocked" and len(result["blocked_intervals"]) == 48


def test_vwap_uses_actual_amount_and_shares_from_the_target_open_through_lunch():
    changes = {
        (0, 0): (400, 400, 10000),
        (14, 0): (1000, 1200, 3, 3300),  # one share at 10, 11 and 12
        (14, 1): (2000, 2000, 7),
        (14, 24): (500, 500, 20),
    }
    result = noise.diagnose(**_sample(changes))
    rows = result["intervals"]
    assert rows[0]["cumulative_vwap_cny"] == 11 and rows[1]["cumulative_vwap_cny"] == D("17.3")
    assert rows[24]["cumulative_shares"] == 2230
    assert rows[24]["cumulative_amount_cny"] == 22273
    with localcontext(Context(prec=48)):
        assert rows[24]["cumulative_vwap_cny"] == D(22273) / 2230


def test_observation_clocks_sources_and_evidence_do_not_assert_historical_access():
    data = _sample()
    report = noise.diagnose(**data)
    assert report["version"] == "intraday_noise_v1"
    assert report["research_only"] and report["diagnostic_only"] and report["ex_post"]
    for flag in ("pit_verified", "execution_eligible", "minute_publication_verified",
                 "target_in_estimate", "observed_after_window", "history_observed_after_open"):
        assert report[flag] is False
    assert report["estimation_sessions"] == 14 and report["required_sessions"] == 15
    assert report["frequency_minutes"] == 5 and report["price_segment"] == "unbroken"
    assert report["timezone"] == "Asia/Shanghai" and report["adjust_type"] == "none"
    assert report["security_type"] == "stock"
    assert report["minute_source_name"] == "synthetic_minutes"
    assert report["anchor_source_name"] == "synthetic_daily"
    assert report["estimation_through"] == DAYS[-2] and report["end"] == DAYS[-1]
    assert report["history_latest_observed_at"] == session_settle_at(DAYS[-2])
    assert len(report["inputs_sha256"]) == 64
    data["bars"][10] = replace(data["bars"][10], observed_at=CUTOFF)
    late = noise.diagnose(**data)
    assert late["history_observed_after_open"] and not late["observed_after_window"]
    assert late["inputs_sha256"] != report["inputs_sha256"]
    assert report["intervals"] == late["intervals"]
    later = CUTOFF + timedelta(days=1)
    data["anchors"][2] = replace(data["anchors"][2], observed_at=later)
    with pytest.raises(ValueError, match="observation"):
        noise.diagnose(**data)
    archived = noise.diagnose(**dict(data, as_of=later))
    assert archived["observed_after_window"] and not archived["pit_verified"]


@pytest.mark.parametrize("stream,index,change,reason", [
    ("bars", 0, {"price_segment": "pre_split"}, "mixed_symbol"),
    ("bars", 456, {"source_name": "different"}, "mixed_symbol"),
    ("bars", 719, {"is_suspended": True}, "untrusted"),
    ("bars", 200, {"adjust_type": "qfq"}, "untrusted"),
    ("bars", 23, {"high": D("10.001")}, "fractional"),
    ("bars", 24, {"end": impact.interval_ends(DAYS[0])[23]}, "interval_end"),
    ("bars", 200, {"volume_shares": D("100.1")}, "fractional"),
    ("bars", 718, {"amount_cny": D("1000.001")}, "fractional"),
    ("bars", 719, {"observed_at": CUTOFF.replace(hour=14)}, "observation"),
    ("anchors", 8, {"previous_trade_date": DAYS[6]}, "predecessor"),
    ("anchors", 5, {"quality_status": "unknown"}, "untrusted"),
    ("anchors", 14, {"observed_at": CUTOFF - timedelta(microseconds=1)}, "observation"),
    ("anchors", 2, {"amount_cny": D("48010"), "volume_shares": D(4801)}, "anchor_mismatch"),
])
def test_common_contract_requires_reconciled_causal_whole_fen_inputs(stream, index, change, reason):
    data = _sample()
    data[stream][index] = replace(data[stream][index], **change)
    with pytest.raises(ValueError, match=reason):
        noise.diagnose(**data)


@pytest.mark.parametrize("symbol", ["510300.SH", "159915.SZ", "000300.SH", "920001.BJ"])
def test_only_shanghai_shenzhen_ordinary_stock_inputs(symbol):
    with pytest.raises(ValueError, match="invalid_identity"):
        noise.diagnose(**_sample(symbol=symbol))


def test_exact_fifteen_full_days_do_not_expand_ten_or_twenty_session_apis():
    data = _sample()
    for fn in (impact.diagnose, correlation.diagnose):
        with pytest.raises(ValueError, match="invalid_exchange_sessions"):
            fn(**data)
    for key in ("bars", "anchors", "sessions"):
        with pytest.raises(ValueError):
            noise.diagnose(**{**data, key: data[key][1:]})
    for day in (CUTOFF.astimezone(UTC), CUTOFF - timedelta(microseconds=1)):
        with pytest.raises(ValueError, match="unsettled"):
            noise.diagnose(**dict(data, as_of=day))
    assert impact.SESSION_COUNT == 10 and correlation.SESSION_COUNT == 20
    with pytest.raises(ValueError, match="invalid_exchange_sessions"):
        noise.diagnose(**_sample(days=DAYS[:-1]))
    with pytest.raises(ValueError, match="invalid_exchange_sessions"):
        noise.diagnose(**_sample(days=(*DAYS, date(2025, 12, 22))))
