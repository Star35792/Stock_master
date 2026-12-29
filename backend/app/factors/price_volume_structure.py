"""Research-only A-share price/volume observations for one completed close.

Inputs are a single stock's comparable adjusted prices and original volumes.
The caller supplies exchange sessions to distinguish a holiday from a missing
bar. No strategy weights, trading direction, label or database access here.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal, localcontext

VERSION = "price_volume_structure_v1"
WINDOW = 20
RETEST_DAYS = 5
LOOKBACK = WINDOW + RETEST_DAYS + 1
ZERO = Decimal(0)
QUANTUM = Decimal("0.0000000001")


@dataclass(frozen=True, slots=True)
class Bar:
    symbol: str
    trade_date: date
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


@dataclass(frozen=True, slots=True)
class Structure:
    signed_r2_20: Decimal
    trend_deviation_20: Decimal
    range_ratio_10_20: Decimal
    close_location: Decimal
    high_volume_stall: bool
    quiet_pullback: bool
    volume_breakout_20: bool
    breakout_retest_5: bool


def _trend(bars: Sequence[Bar]) -> tuple[Decimal, Decimal, Decimal]:
    # Doubled centered time coordinates keep the regression in fixed point.
    mean = sum(b.close for b in bars) / WINDOW
    x = range(1-WINDOW, WINDOW, 2)
    xx = sum(t*t for t in x)
    xy = sum(t*(b.close-mean) for t, b in zip(x, bars, strict=True))
    yy = sum((b.close-mean)**2 for b in bars)
    signed_r2 = xy*abs(xy)/(xx*yy) if yy else ZERO
    fitted = mean + (WINDOW-1)*xy/xx
    return signed_r2, (bars[-1].close-fitted)/bars[-1].close, mean


def _span(bars: Sequence[Bar]) -> Decimal:
    return max(b.high for b in bars) - min(b.low for b in bars)


def _retest(bars: Sequence[Bar]) -> bool:
    """Only the most recent prior close above its previous 20 highs qualifies."""
    today = bars[-1]
    for i in range(len(bars)-2, WINDOW-1, -1):
        level = max(b.high for b in bars[i-WINDOW:i])
        if bars[i].close > level:
            return (
                level*99 <= today.low*100 <= level*101
                and all(b.close >= level for b in bars[i+1:])
            )
    return False


def measure(
    bars: Sequence[Bar], *, sessions: Sequence[date], trade_date: date,
) -> Structure | None:
    """Use exactly 26 consecutive exchange closes through trade_date, never later bars.

    Return None for a missing observation, including a short warm-up. An
    ambiguous sequence or invalid field is a data error, not a neutral signal.
    """
    days = [d for d in sessions if d <= trade_date][-LOOKBACK:]
    if days != sorted(set(days)):
        raise ValueError("exchange sessions must be unique and ordered")
    if len(days) < LOOKBACK or days[-1] != trade_date:
        return None
    history = [b for b in bars if days[0] <= b.trade_date <= trade_date]
    dates = [b.trade_date for b in history]
    if dates != sorted(set(dates)) or len({b.symbol for b in history}) > 1:
        raise ValueError("expected a single stock ordered by unique trade date")
    if dates != days:
        return None
    for bar in history:
        values = (bar.high, bar.low, bar.close, bar.volume)
        if (not bar.symbol or any(not isinstance(v, Decimal) or not v.is_finite() or v <= 0
                                  for v in values)
                or not bar.low <= bar.close <= bar.high):
            raise ValueError("expected positive, consistent Decimal prices and volume")

    with localcontext(prec=48, rounding=ROUND_HALF_EVEN):
        now, previous = history[-1], history[-2]
        prior = history[-WINDOW-1:-1]
        mean_volume = sum(b.volume for b in prior)/WINDOW
        signed_r2, deviation, mean = _trend(history[-WINDOW:])
        width = _span(history[-WINDOW:])
        span = now.high-now.low
        level = now.close-now.low
        return Structure(
            signed_r2_20=signed_r2.quantize(QUANTUM),
            trend_deviation_20=deviation.quantize(QUANTUM),
            range_ratio_10_20=(_span(history[-10:])/width if width else ZERO).quantize(QUANTUM),
            close_location=(level/span if span else Decimal("0.5")).quantize(QUANTUM),
            high_volume_stall=now.volume*2 >= mean_volume*3 and now.close <= previous.close,
            quiet_pullback=mean < now.close < previous.close and now.volume*5 < mean_volume*4,
            volume_breakout_20=(
                span > 0 and 3*level >= 2*span and now.volume*5 >= mean_volume*6
                and now.close > max(b.high for b in prior)
            ),
            breakout_retest_5=_retest(history),
        )
