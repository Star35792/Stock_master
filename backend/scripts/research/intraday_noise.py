"""Ex-post, five-minute volatility bands for a single mainland stock session.

Only caller-supplied, reconciled inputs are accepted. A digest documents the
calculation but cannot establish publication, availability or execution.
The target session contributes no observations to its own band-width estimates.
"""

import json
from collections.abc import Sequence
from datetime import date, datetime, time
from fractions import Fraction
from hashlib import sha256
from itertools import chain, islice

from app.utils.trading_session import SHANGHAI
from scripts.research.intraday_volume_impact import (
    BARS_PER_SESSION,
    NOISE_SESSIONS,
    DailyAnchor,
    MinuteBar,
    _decimal,
    _Units,
    _validated_window,
    interval_ends,
)

VERSION = "intraday_noise_v1"
SESSION_COUNT = NOISE_SESSIONS
HISTORY = SESSION_COUNT - 1


def _position(close: int, lower: Fraction, upper: Fraction) -> str:
    """Compare in fen before decimal presentation, including collapsed bands."""
    if close > upper:
        return "above_upper"
    if close < lower:
        return "below_lower"
    if close == upper:
        return "at_both" if close == lower else "at_upper"
    return "at_lower" if close == lower else "inside"


def _width(history: list[list[_Units]], index: int) -> Fraction:
    # At every time of day, use that historical session's own opening price.
    return sum(
        Fraction(abs(day[index].close - day[0].opening), day[0].opening) for day in history
    ) / HISTORY


def _digest(scope, groups, bars, anchors):
    # The validated grid fixes interval order. Reconciled anchors are recoverable
    # from the integer OHLC, shares and fen, plus these dates and observation times.
    evidence = [
        VERSION, scope, groups, [bar.observed_at for bar in bars],
        [(a.trade_date, a.previous_trade_date, a.observed_at) for a in anchors],
    ]
    data = json.dumps(evidence, default=str, sort_keys=True, separators=(",", ":"))
    return sha256(data.encode()).hexdigest()


def diagnose(
    *, sessions: Sequence[date], bars: Sequence[MinuteBar], anchors: Sequence[DailyAnchor],
    as_of: datetime,
) -> dict:
    """Validate fifteen full sessions. Describe the last one after settlement."""
    groups, scope = _validated_window(
        SESSION_COUNT, sessions=sessions, bars=bars, anchors=anchors, as_of=as_of,
    )
    history, target = groups[:-1], groups[-1]
    opening, prior = target[0].opening, history[-1][-1].close
    previous_rows = chain(islice(bars, HISTORY * BARS_PER_SESSION), islice(anchors, HISTORY))
    history_seen = max(row.observed_at for row in previous_rows)
    target_start = datetime.combine(sessions[-1], time(9, 30), SHANGHAI)
    intervals, blocked = [], []
    shares = fen = 0
    for i, end in enumerate(interval_ends(sessions[-1])):
        row = target[i]
        shares += row.shares
        fen += row.fen
        width = _width(history, i)
        lower = min(opening, prior) * (1 - width)
        upper = max(opening, prior) * (1 + width)
        valid = lower > 0
        if not valid:
            blocked.append(end)
        intervals.append(dict(
            end=end, status="ok" if valid else "blocked",
            close_cny=_decimal(Fraction(row.close, 100)),
            mean_absolute_move=_decimal(width), move_numerator=width.numerator,
            move_denominator=width.denominator,
            lower_cny=_decimal(lower / 100) if valid else None,
            upper_cny=_decimal(upper / 100) if valid else None,
            position=_position(row.close, lower, upper) if valid else None,
            reason=None if valid else "nonpositive_lower_bound",
            cumulative_shares=shares, cumulative_amount_cny=_decimal(Fraction(fen, 100)),
            cumulative_vwap_cny=_decimal(Fraction(fen, 100 * shares)),
        ))
    status = "partial" if blocked else "ok"
    if len(blocked) == BARS_PER_SESSION:
        status = "blocked"
    return dict(
        version=VERSION, **scope, research_only=True, diagnostic_only=True, ex_post=True,
        pit_verified=False, execution_eligible=False, minute_publication_verified=False,
        security_type="stock", adjust_type="none", timezone=SHANGHAI.key,
        frequency_minutes=5, intervals_per_day=BARS_PER_SESSION, required_sessions=SESSION_COUNT,
        estimation_sessions=HISTORY, estimation_through=sessions[-2], target_in_estimate=False,
        history_latest_observed_at=history_seen,
        history_observed_after_open=history_seen > target_start,
        open_cny=_decimal(Fraction(opening, 100)), prior_close_cny=_decimal(Fraction(prior, 100)),
        status=status, blocked_intervals=blocked, intervals=intervals,
        inputs_sha256=_digest(scope, groups, bars, anchors),
    )
