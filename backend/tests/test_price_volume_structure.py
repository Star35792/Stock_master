from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D, localcontext

import pytest

from app.factors.price_volume_structure import LOOKBACK, Bar, measure

DAYS = [date(2026, 1, 1) + timedelta(days=i) for i in range(LOOKBACK+1)]


def sample():
    return [Bar("600036.SH", d, D(101), D(99), D(100), D(100)) for d in DAYS[:-1]]


def read(bars):
    return measure(bars, sessions=DAYS, trade_date=DAYS[-2])


def test_signed_trend_and_range_are_scale_free():
    bars = [replace(b, high=D(i+2), low=D(i+1), close=D(i+2))
            for i, b in enumerate(sample())]
    with localcontext(prec=6):
        result = read(bars)
    assert result.signed_r2_20 == 1
    assert result.trend_deviation_20 == 0
    assert result.range_ratio_10_20 == D(".5")
    assert result.close_location == 1
    mirrored = [replace(b, high=40-b.low, low=40-b.high, close=40-b.close) for b in bars]
    assert read(mirrored).signed_r2_20 == -1
    scaled = [replace(b, high=b.high*5, low=b.low*5, close=b.close*5) for b in bars]
    assert read(scaled) == result


def test_flat_range_does_not_fabricate_a_breakout():
    bars = [replace(b, high=b.close, low=b.close) for b in sample()]
    result = read(bars)
    assert result.signed_r2_20 == result.range_ratio_10_20 == 0
    assert result.close_location == D(".5")
    assert not result.volume_breakout_20
    assert not result.breakout_retest_5


def test_breakout_uses_previous_high_and_previous_volume_only():
    bars = sample()
    bars[-1] = replace(bars[-1], high=D(105), close=D(103), volume=D(120))
    assert read(bars).volume_breakout_20
    assert read(bars).trend_deviation_20 > 0
    assert not read(bars[:-1]+[replace(bars[-1], volume=D("119.99"))]).volume_breakout_20
    bars[-21] = replace(bars[-21], high=D(103))
    assert not read(bars).volume_breakout_20
    assert read(bars).close_location == D("0.6666666667")


def test_retest_requires_a_recent_held_level_and_an_actual_touch():
    bars = sample()
    bars[-6] = replace(bars[-6], high=D(106), close=D(104))
    for i in range(-5, 0):
        bars[i] = replace(bars[i], high=D(105), low=D(101), close=D(102))
    assert read(bars).breakout_retest_5
    assert not read(bars[:-1]+[replace(bars[-1], low=D(99))]).breakout_retest_5
    bars[-3] = replace(bars[-3], close=D(100), low=D(99))
    assert not read(bars).breakout_retest_5


def test_volume_states_and_append_only_invariance():
    bars = sample()
    bars[-1] = replace(bars[-1], volume=D(150))
    assert read(bars).high_volume_stall
    bars[-2] = replace(bars[-2], high=D(105), close=D(104))
    bars[-1] = replace(bars[-1], volume=D(79), close=D(101))
    assert read(bars).quiet_pullback
    assert not read(bars[:-1]+[replace(bars[-1], volume=D(80))]).quiet_pullback
    future = replace(bars[-1], trade_date=DAYS[-1], high=D(10000), volume=D(10**8))
    assert measure(bars, sessions=DAYS[:-1], trade_date=DAYS[-2]) == read([*bars, future])


def test_warmup_gaps_and_nontrading_dates_never_generate_states():
    bars = sample()
    assert read(bars[1:]) is None
    assert read(bars[:5]+bars[6:]) is None
    assert measure(bars, sessions=DAYS, trade_date=DAYS[3]) is None
    assert measure(bars, sessions=DAYS[:-2], trade_date=DAYS[-2]) is None
    with pytest.raises(ValueError, match="unique"):
        read([bars[0], *bars])
    with pytest.raises(ValueError, match="single stock"):
        read([replace(bars[0], symbol="000001.SZ"), *bars[1:]])


@pytest.mark.parametrize("bad", [D("NaN"), D("Infinity"), D(0), D(102), 100.0, None])
def test_invalid_inputs_fail_closed(bad):
    bars = sample()
    with pytest.raises(ValueError, match="Decimal"):
        read([replace(bars[0], close=bad), *bars[1:]])
