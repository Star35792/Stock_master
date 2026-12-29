"""Single-session price-location and shadow measurements on a calendar-aligned stock."""

from collections import defaultdict
from datetime import date
from decimal import Decimal, localcontext
from fractions import Fraction
from itertools import pairwise
from typing import NamedTuple

from scripts.research.stock_path_indicators import CONTEXT, Observation, adjustment_terms

WINDOW, PREVIOUS, TAIL = 20, 5, 4
HISTORY = WINDOW + PREVIOUS
SHADOWS = ("upper", "lower", "high_minus_close", "close_minus_low")


class Candle(NamedTuple):
    row: Observation
    open: Decimal | None = None
    high: Decimal | None = None
    low: Decimal | None = None


def _positive(x) -> bool:
    return type(x) is Decimal and x.is_finite() and x > 0


def _invalid(bar: Candle) -> str | None:
    row, opening, high, low = bar
    if row.blocked:
        return row.blocked
    if not _positive(row.volume) or not _positive(row.amount):
        return "invalid_volume_or_amount"
    if any(not _positive(x) or x.as_tuple().exponent < -4 or x >= 10**14
           for x in (opening, high, low, row.close)):
        return "invalid_price"
    if not low <= opening <= high or not low <= row.close <= high:
        return "inconsistent_ohlc"
    return None


def _decimal(value: Fraction) -> Decimal:
    return Decimal(value.numerator) / Decimal(value.denominator)


def _ratio(value: Fraction) -> str:
    return format(_decimal(value), ".24g")


def _tail(pairs: list[tuple[Fraction, Fraction]], *, upper: bool):
    ordered = sorted(pairs, key=lambda pair: pair[0], reverse=upper)
    cutoff = ordered[TAIL - 1][0]
    tied = [a for p, a in ordered if p == cutoff]
    strict = [a for p, a in ordered[:TAIL] if p != cutoff]
    # The remaining mass is spread evenly over all boundary observations.
    weight = Fraction(TAIL - len(strict), len(tied))
    mean = (sum(strict) + sum(tied) * weight) / TAIL
    return mean, cutoff, len(tied)


def _amplitude(daily, comparable) -> dict:
    result = dict(mean=None, high=None, low=None, high_minus_low=None, tail_sessions=TAIL)
    if len(daily) < WINDOW:
        return dict(result, blocker="incomplete_prices")
    values = daily[-WINDOW:]
    result["mean"] = _ratio(sum(values) / WINDOW)
    if len(comparable) < WINDOW:
        return dict(result, blocker="incomparable_closes")
    if not all(values):
        return dict(result, blocker="one_price_session")
    high, ceiling, n_high = _tail(comparable[-WINDOW:], upper=True)
    low, floor, n_low = _tail(comparable[-WINDOW:], upper=False)
    if ceiling == floor:
        return dict(result, blocker="overlapping_price_groups")
    return dict(
        result, blocker=None, high=_ratio(high), low=_ratio(low),
        high_minus_low=_ratio(high - low), ties_high=n_high, ties_low=n_low,
    )


def _shadows(points: list[tuple[date, Fraction]]) -> dict:
    ratios, zeros = [], []
    for i in range(PREVIOUS, len(points)):
        day, length = points[i]
        baseline = sum(x for _, x in points[i-PREVIOUS:i])
        if not baseline:
            zeros.append(day)
            ratios.clear()
        else:
            ratios.append(length * PREVIOUS / baseline)
    result = dict(
        current=_ratio(ratios[-1]) if ratios else None,
        mean_20=None, sample_std_20=None, zero_scale_dates=zeros,
        consecutive_ratios=len(ratios),
    )
    if len(ratios) == WINDOW:
        mean = sum(ratios) / WINDOW
        variance = sum((r-mean)**2 for r in ratios) / (WINDOW-1)
        result.update(mean_20=_ratio(mean), sample_std_20=format(_decimal(variance).sqrt(), ".24g"))
    return result


def measurements(rows: list[Candle]) -> dict:
    """One row per expected calendar date, including empty or blocked rows."""
    if (not rows or len(rows) > HISTORY or any(type(x.row.day) is not date for x in rows)
            or any(a.row.day >= b.row.day for a, b in pairwise(rows))):
        raise ValueError("expected_ascending_sessions")
    with localcontext(CONTEXT):
        return _window(rows)


def _window(rows: list[Candle]) -> dict:
    previous, scale = None, Fraction(1)
    daily, comparable, one_price = [], [], []
    gaps = defaultdict(list)
    shadows = {name: [] for name in SHADOWS}
    today = None
    for bar in rows:
        row, opening, high, low = bar
        bad_bar = error = _invalid(bar)
        if not error and previous is not None:
            terms = adjustment_terms(row, previous)
            if terms is None:
                error = "ambiguous_distribution"
            else:
                scale *= Fraction(terms[0]) / Fraction(terms[1])
        if error:
            gaps[error].append(row.day)
            previous, scale = None, Fraction(1)
            comparable.clear()
            for lengths in shadows.values():
                lengths.clear()
            # An uncertain ex-date cuts only the cross-day price scale.
            if bad_bar:
                today = None
                daily.clear()
                continue
        previous = row.close
        amplitude = Fraction(high) / Fraction(low) - 1
        if high == low:
            one_price.append(row.day)
        daily.append(amplitude)
        comparable.append((Fraction(row.close) * scale, amplitude))
        lengths = (
            high - max(opening, row.close), min(opening, row.close) - low,
            high - row.close, row.close - low,
        )
        today = dict(zip(SHADOWS, lengths, strict=True), amplitude=_ratio(amplitude))
        for name, length in zip(SHADOWS, lengths, strict=True):
            shadows[name].append((row.day, Fraction(length) * scale))
    amplitude_20 = _amplitude(daily, comparable)
    normalized = {name: _shadows(points) for name, points in shadows.items()}
    complete = not amplitude_20["blocker"] and all(
        value["mean_20"] is not None for value in normalized.values()
    )
    return dict(
        status="ok" if complete else "partial" if today else "blocked",
        today=today, amplitude_20=amplitude_20, normalized_shadows=normalized,
        contiguous_prices=len(daily), comparable_prices=len(comparable),
        one_price_dates=one_price, gaps=dict(gaps),
    )
