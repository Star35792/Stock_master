"""Twenty-session intraday price/volume diagnostics for externally verified data.

This describes one stock's five-minute observations. There is no
cross-sectional neutralization, composite factor, trading rule or archive reader.
"""

from collections.abc import Sequence
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Context, Decimal, localcontext
from fractions import Fraction

from scripts.research.intraday_volume_impact import (
    BARS_PER_SESSION,
    CORRELATION_SESSIONS,
    DailyAnchor,
    MinuteBar,
    _decimal,
    _Units,
    _validated_window,
)

SESSION_COUNT = CORRELATION_SESSIONS


def _root(value: Fraction) -> Fraction:
    # Keep guard digits through the twenty-day operations. Equal squared
    # correlations reduce to the same fraction even at different price scales.
    with localcontext(Context(prec=192, rounding=ROUND_HALF_UP)):
        return Fraction((Decimal(value.numerator) / Decimal(value.denominator)).sqrt())


def _pearson(rows: list[_Units]) -> tuple[Fraction | None, list[str]]:
    """Centered integer moments of close in fen and volume in shares."""
    n = len(rows)
    sx = sum(r.close for r in rows)
    sy = sum(r.shares for r in rows)
    xx = n * sum(r.close**2 for r in rows) - sx**2
    yy = n * sum(r.shares**2 for r in rows) - sy**2
    zero = [name for name, moment in (("close", xx), ("volume_shares", yy)) if not moment]
    if zero:
        return None, zero
    xy = n * sum(r.close*r.shares for r in rows) - sx*sy
    magnitude = _root(Fraction(xy**2, xx*yy))
    return (-magnitude if xy < 0 else magnitude), []


def _summary(values: list[Fraction]) -> dict:
    if len(values) != SESSION_COUNT:
        return dict(mean=None, sample_std=None, slope_per_session=None)
    n = len(values)
    mean = sum(values, Fraction()) / n
    variance = sum((v-mean)**2 for v in values) / (n-1)
    # Center the session ordinal for OLS with an intercept. A weekend does
    # not add two units of time between Friday's and Monday's observations.
    center = Fraction(n+1, 2)
    x = [i - center for i in range(1, n+1)]
    slope = sum(t*(v-mean) for t, v in zip(x, values, strict=True)) / sum(t*t for t in x)
    return dict(
        mean=_decimal(mean), sample_std=_decimal(_root(variance)),
        slope_per_session=_decimal(slope),
    )


def diagnose(
    *, sessions: Sequence[date], bars: Sequence[MinuteBar], anchors: Sequence[DailyAnchor],
    as_of: datetime,
) -> dict:
    """Require a complete, reconciled window. Keep undefined days in their original positions."""
    groups, scope = _validated_window(
        SESSION_COUNT, sessions=sessions, bars=bars, anchors=anchors, as_of=as_of,
    )
    daily, values, degenerate = [], [], []
    for day, rows in zip(sessions, groups, strict=True):
        coefficient, zero = _pearson(rows)
        if coefficient is None:
            degenerate.append(day)
        else:
            values.append(coefficient)
        daily.append(dict(
            trade_date=day, pearson=None if coefficient is None else _decimal(coefficient),
            zero_variance_fields=zero,
        ))
    return dict(
        version="intraday_correlation_v1", **scope, research_only=True, diagnostic_only=True,
        pit_verified=False, execution_eligible=False, neutralized=False, complete_cpv=False,
        frequency_minutes=5, intervals_per_day=BARS_PER_SESSION, required_sessions=SESSION_COUNT,
        inputs=("close", "volume_shares"), sample_ddof=1, trend_with_intercept=True,
        status="blocked" if degenerate else "ok", degenerate_dates=degenerate, daily=daily,
        **_summary(values),
    )
