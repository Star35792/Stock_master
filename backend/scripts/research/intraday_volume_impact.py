"""Pure, ex-post volume-weighted price comparison for ten five-minute sessions.

The caller supplies an independent exchange calendar, published unadjusted
quotes, daily anchors, and one verified price segment uninterrupted by ex-dates.
This module checks consistency. It cannot authenticate the caller's evidence,
identify trading participants, or turn a pro-rata allocation into actual fills.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Context, Decimal, localcontext
from fractions import Fraction
from typing import NamedTuple

from app.market.stock_board import stock_board
from app.utils.trading_session import SHANGHAI, session_settle_at
from scripts.ingest.price_volume_bounds import feasible_prints

SESSION_COUNT = 10
NOISE_SESSIONS = 15
CORRELATION_SESSIONS = 20
BARS_PER_SESSION = 48
TARGET = Fraction(1, 5)


def interval_ends(day: date) -> tuple[datetime, ...]:
    """Shanghai wall-clock endpoints. A calendar, not this grid, decides open days."""
    if type(day) is not date:
        raise ValueError("expected_trade_date")
    return tuple(
        datetime.combine(day, start, SHANGHAI) + timedelta(minutes=5*i)
        for start in (time(9, 30), time(13)) for i in range(1, 25)
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class _Quote:
    symbol: str
    source_name: str
    price_segment: str
    adjust_type: str
    quality_status: str
    is_suspect: bool
    is_suspended: bool
    observed_at: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume_shares: Decimal
    amount_cny: Decimal


@dataclass(frozen=True, slots=True, kw_only=True)
class MinuteBar(_Quote):
    """Five-minute interval, labelled by its end in Asia/Shanghai."""

    end: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class DailyAnchor(_Quote):
    """Trusted daily OHLC and totals joined with the exchange calendar predecessor.

    observed_at is the selected source row's import time, not the session close.
    """

    trade_date: date
    previous_trade_date: date | None


class _Units(NamedTuple):
    opening: int
    high: int
    low: int
    close: int
    shares: int
    fen: int


def _local(value) -> bool:
    return (type(value) is datetime and getattr(value.tzinfo, "key", None) == SHANGHAI.key
            and not value.fold)


def _integer(value: Decimal, scale: int, *, digits: int = 20) -> int:
    if (type(value) is not Decimal or not value.is_finite() or value <= 0
            or value.as_tuple().exponent < -24 or value.adjusted() >= digits):
        raise ValueError("invalid_decimal")
    exact = Fraction(value) * scale
    if exact.denominator != 1:
        raise ValueError("fractional_price_tick_share_or_fen")
    return exact.numerator


def _units(row: _Quote, identity: tuple, earliest: datetime, as_of: datetime) -> _Units:
    if (row.symbol, row.source_name, row.price_segment) != identity:
        raise ValueError("mixed_symbol_source_or_segment")
    if (row.adjust_type != "none" or row.quality_status != "trusted"
            or row.is_suspect is not False or row.is_suspended is not False):
        raise ValueError("untrusted_adjusted_or_suspended")
    if not _local(row.observed_at) or not earliest <= row.observed_at <= as_of:
        raise ValueError("observation_outside_window")
    opening, high, low, close = (
        _integer(p, 100, digits=14) for p in (row.open, row.high, row.low, row.close)
    )
    shares = _integer(row.volume_shares, 1)
    fen = _integer(row.amount_cny, 100)
    if not feasible_prints(opening, high, low, close, shares, fen):
        raise ValueError("inconsistent_price_volume_amount")
    return _Units(opening, high, low, close, shares, fen)


def _aggregate(rows: list[_Units]) -> _Units:
    return _Units(
        rows[0].opening, max(r.high for r in rows), min(r.low for r in rows), rows[-1].close,
        sum(r.shares for r in rows), sum(r.fen for r in rows),
    )


def _decimal(value: Fraction) -> Decimal:
    with localcontext(Context(prec=48, rounding=ROUND_HALF_UP)):
        return Decimal(value.numerator) / Decimal(value.denominator)


def _compare(rows: list[_Units]) -> dict:
    # Squaring |close/open - 1| / sqrt(shares) preserves order and exact ties.
    groups: dict[Fraction, tuple[int, int]] = {}
    for r in rows:
        score = Fraction((r.close-r.opening)**2, r.opening**2 * r.shares)
        shares, fen = groups.get(score, (0, 0))
        groups[score] = shares + r.shares, fen + r.fen
    total = sum(r.shares for r in rows)
    overall = Fraction(sum(r.fen for r in rows), 100 * total)
    result = dict(
        total_shares=total, all_vwap_cny=_decimal(overall), distinct_scores=len(groups),
        target_volume_fraction=_decimal(TARGET), high_impact_shares=None,
        high_impact_vwap_cny=None, high_impact_to_all_vwap=None, boundary=None,
    )
    if len(groups) == 1:
        return dict(result, status="indistinguishable_impact")
    target = total * TARGET
    used = amount = 0
    for score in sorted(groups, reverse=True):
        shares, fen = groups[score]
        if used + shares < target:
            used += shares
            amount += fen
            continue
        # Interpolate the entire boundary group, including its actual amount.
        # This is a research weight, possibly corresponding to fractional shares.
        weight = (target - used) / shares
        vwap = (amount + weight * fen) / (100 * target)
        result.update(
            status="ok", high_impact_shares=_decimal(target),
            high_impact_vwap_cny=_decimal(vwap), high_impact_to_all_vwap=_decimal(vwap / overall),
            boundary=dict(
                squared_impact=_decimal(score), shares_in_group=shares, shares_above_group=used,
                weight=_decimal(weight), numerator=weight.numerator, denominator=weight.denominator,
            ),
        )
        return result
    raise ArithmeticError("unreachable_volume_target")


def _validated_window(
    count: int, *, sessions: Sequence[date], bars: Sequence[MinuteBar],
    anchors: Sequence[DailyAnchor], as_of: datetime,
) -> tuple[list[list[_Units]], dict]:
    """Validate full sessions and their independently supplied daily anchors.

    as_of is the audit time, possibly much later than the last session.
    observed_after_window flags observations after that session's settlement.
    Each feed must be internally consistent. Their providers can differ.
    """
    if (count not in (SESSION_COUNT, NOISE_SESSIONS, CORRELATION_SESSIONS)
            or len(sessions) != count
            or any(type(d) is not date or d.weekday() >= 5 for d in sessions)
            or tuple(sessions) != tuple(sorted(set(sessions)))):
        raise ValueError("invalid_exchange_sessions")
    settled = session_settle_at(sessions[-1])
    if not _local(as_of) or as_of < settled:
        raise ValueError("invalid_or_unsettled_as_of")
    if (len(anchors) != count or len(bars) != count * BARS_PER_SESSION
            or not all(type(a) is DailyAnchor for a in anchors)
            or not all(type(b) is MinuteBar for b in bars)):
        raise ValueError("incomplete_or_invalid_inputs")
    first = anchors[0]
    daily_id = (first.symbol, first.source_name, first.price_segment)
    minute_id = (first.symbol, bars[0].source_name, first.price_segment)
    if (not all(type(s) is str and s and s == s.strip() for s in (*daily_id, bars[0].source_name))
            or not first.symbol.endswith((".SH", ".SZ"))
            or first.symbol != first.symbol.upper() or stock_board(first.symbol) is None):
        raise ValueError("invalid_identity")
    validated = []
    for i, (day, anchor) in enumerate(zip(sessions, anchors, strict=True)):
        previous = anchor.previous_trade_date
        if (type(anchor.trade_date) is not date or anchor.trade_date != day
                or (i and previous != sessions[i-1])
                or previous is not None and (
                    type(previous) is not date or previous.weekday() >= 5 or previous >= day
                )):
            raise ValueError("session_or_predecessor_mismatch")
        daily = _units(anchor, daily_id, session_settle_at(day), as_of)
        rows = []
        for j, end in enumerate(interval_ends(day)):
            bar = bars[i*BARS_PER_SESSION+j]
            if not _local(bar.end) or bar.end != end:
                raise ValueError("unexpected_interval_end")
            rows.append(_units(bar, minute_id, end, as_of))
        if _aggregate(rows) != daily:
            raise ValueError("daily_anchor_mismatch")
        validated.append(rows)
    latest = max(row.observed_at for row in (*bars, *anchors))
    return validated, dict(
        symbol=first.symbol, minute_source_name=bars[0].source_name,
        anchor_source_name=first.source_name, price_segment=first.price_segment,
        window_settled_at=settled, latest_observed_at=latest,
        observed_after_window=latest > settled, start=sessions[0], end=sessions[-1], as_of=as_of,
    )


def diagnose(
    *, sessions: Sequence[date], bars: Sequence[MinuteBar], anchors: Sequence[DailyAnchor],
    as_of: datetime,
) -> dict:
    """Compare exactly ten consecutive sessions supplied in chronological order."""
    groups, scope = _validated_window(
        SESSION_COUNT, sessions=sessions, bars=bars, anchors=anchors, as_of=as_of,
    )
    return dict(
        version="intraday_volume_impact_v1", research_only=True, diagnostic_only=True,
        pit_verified=False,
        execution_eligible=False, participant_identity_inferred=False,
        allocation="pro_rata_interpolation_within_equal_scores", **scope,
        **_compare([row for day in groups for row in day]),
    )
