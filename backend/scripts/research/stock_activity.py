"""Activity-conditioned price changes and traded-price bias at one settled close.

The published daily table has no count of individual executions. That split
remains a separate arithmetic check, never estimated from shares or intervals.
"""

import argparse
import json
from datetime import date
from decimal import Context, Decimal, DecimalException, localcontext
from fractions import Fraction
from math import prod

import duckdb

from scripts.ingest.price_volume_bounds import feasible_prints
from scripts.research import (
    stock_candle_snapshot as candles,
    stock_path_snapshot as market,
    stock_session_returns as returns,
)
from scripts.research.stock_candles import Candle, _invalid

VERSION = "stock_activity_v1"
WINDOW = returns.WINDOW
COUNT_DAYS = 20
SHORT, LONG = 5, 30


def _split(scores: list[Fraction], changes: list[Fraction]) -> dict:
    """Equal mass in each half. Split a boundary tie without reference to returns."""
    n = len(scores)
    if n != len(changes) or n not in (COUNT_DAYS, WINDOW):
        raise ValueError("invalid_split_size")
    half = n // 2
    threshold = sorted(scores)[half-1]
    equal = scores.count(threshold)
    below = sum(s < threshold for s in scores)
    weight = Fraction(half - below, equal)
    result = dict(
        observations=n, boundary_sessions=equal,
        low_boundary_weight=dict(numerator=weight.numerator, denominator=weight.denominator),
        low_sum=None, high_sum=None, high_minus_low=None,
    )
    if equal == n:
        return dict(result, blocker="indistinguishable_activity")
    low = sum(
        r if s < threshold else r * weight if s == threshold else Fraction()
        for s, r in zip(scores, changes, strict=True)
    )
    high = sum(changes) - low
    result.update(
        low_sum=returns._value(low), high_sum=returns._value(high),
        high_minus_low=returns._value(high - low), blocker=None,
    )
    return result


def _amplitude(rows, moves):
    missing = [p.day for p in moves[1:] if p.close_return is None]
    flat = [c.row.day for c in rows[1:] if not _invalid(c) and c.high == c.low]
    invalid = [c.row.day for c in rows if _prints(c) is None]
    result = dict(
        missing_return_dates=missing, one_price_dates=flat, low_sum=None, high_sum=None,
        high_minus_low=None, calendar_shortfall=WINDOW+1-len(rows), invalid_trade_dates=invalid,
    )
    if len(rows) != WINDOW + 1 or missing:
        return dict(result, blocker="incomplete_changes")
    if invalid:
        return dict(result, blocker="infeasible_trades")
    if flat:
        return dict(result, blocker="one_price_session")
    scores = [Fraction(c.high) / Fraction(c.low) - 1 for c in rows[1:]]
    return dict(result, **_split(scores, [p.close_return for p in moves[1:]]))


def _prints(c: Candle) -> tuple[int, int] | None:
    """Return only whole shares and fen consistent with the quoted extremes."""
    if _invalid(c):
        return None
    prices = c.open, c.high, c.low, c.row.close
    volume, amount = c.row.volume, c.row.amount
    if any(x.as_tuple().exponent < -4 or x >= 10**20 for x in (volume, amount)):
        return None
    values = [Fraction(x)*100 for x in prices] + [Fraction(volume), Fraction(amount)*100]
    if any(x.denominator != 1 for x in values):
        return None
    integers = [x.numerator for x in values]
    if not feasible_prints(*integers):
        return None
    return integers[-2], integers[-1]


def split_by_trade_size(rows: list[Candle], counts: dict[date, int]) -> dict:
    """Pure check only. Caller must certify the calendar and counts for this one stock."""
    if len(rows) != COUNT_DAYS + 1 or set(counts) != {c.row.day for c in rows[1:]}:
        raise ValueError("incomplete_trade_count_dates")
    moves, gaps = returns.decompose(rows)
    if gaps or _prints(rows[0]) is None:
        raise ValueError("incomplete_changes")
    scores = []
    for c in rows[1:]:
        units = _prints(c)
        count = counts[c.row.day]
        if not units or type(count) is not int or not 0 < count <= units[0]:
            raise ValueError("invalid_trade_count_or_amount")
        if c.high != c.low:
            # With at least one spare print the residual can always be
            # allocated at the extremes plus at most one interior price.
            required = [c.open, c.row.close]
            required.extend(p for p in (c.high, c.low) if p not in required)
            if count < len(required):
                raise ValueError("invalid_trade_count_or_amount")
            if count == len(required):
                # No spare print. Prove feasibility by adding size only to
                # the already observed extremes. Decline ambiguous allocations.
                left = units[1] - sum(Fraction(p)*100 for p in required)
                extra = units[0] - count
                residue = left - extra * Fraction(c.low)*100
                if residue % ((Fraction(c.high)-Fraction(c.low))*100):
                    raise ValueError("unverified_minimum_print_count")
        scores.append(Fraction(units[1], count))
    return dict(
        research_only=True, execution_eligible=False, pit_verified=False,
        **_split(scores, [p.close_return for p in moves[1:]]),
    )


def _prices(totals):
    """Return both VWAPs in yuan and their unrounded ratio."""
    daily_mean = sum(Fraction(fen, shares) for shares, fen in totals) / len(totals)
    weighted = Fraction(sum(f for _, f in totals), sum(s for s, _ in totals))
    return daily_mean / 100, weighted / 100, daily_mean / weighted


def _log(ratio: Fraction) -> Decimal:
    # A nearly equal pair can differ beyond the precision of either displayed
    # price. Below 1e-80, log(1+x) differs from x by less than 1e-79 relative.
    delta = ratio.numerator - ratio.denominator
    with localcontext(Context(prec=160)):
        if abs(delta)*10**80 < ratio.denominator:
            return Decimal(delta) / Decimal(ratio.denominator)
        return (Decimal(ratio.numerator) / Decimal(ratio.denominator)).ln()


def _vwap_windows(rows):
    sample = rows[-(2*LONG-1):]
    data = [_prints(c) for c in sample]

    def inspect(period, *, smooth=False):
        window = period + LONG - 1 if smooth else period
        days = sample[-window:]
        bad = [c.row.day for c, t in zip(days, data[-window:], strict=True) if not t]
        breaks = [c.row.day for c in days[1:] if c.row.distributions]
        result = dict(
            calendar_shortfall=window-len(days), invalid_trade_dates=bad,
            scale_break_dates=breaks, value=None,
        )
        if bad or breaks or len(days) < window:
            return dict(result, blocker="incomplete_or_incomparable_trades")
        if smooth:
            recent = data[-window:]
            # Sum of logs = log of the product. Reciprocal ratios must cancel
            # exactly before the single transcendental operation.
            combined = prod(_prices(recent[i:i+period])[2] for i in range(LONG))
            with localcontext(Context(prec=80)):
                value = _log(combined) / LONG
        else:
            simple, weighted, ratio = _prices(data[-window:])
            value = _log(ratio)
            result.update(
                mean_daily_vwap_cny=returns._value(simple),
                period_vwap_cny=returns._value(weighted),
            )
        with localcontext(Context(prec=48)):
            result.update(blocker=None, value=format(value, ".24g"))
        return result

    return dict(
        apb_5=inspect(SHORT), apb_30=inspect(LONG),
        mean_of_30_apb_5=inspect(SHORT, smooth=True),
        mean_of_30_apb_30=inspect(LONG, smooth=True),
    )


def measurements(rows: list[Candle]) -> dict:
    moves, gaps = returns.decompose(rows)
    parts = dict(amplitude_60=_amplitude(rows, moves), **_vwap_windows(rows))
    available = sum(v["blocker"] is None for v in parts.values())
    return dict(
        status="ok" if available == len(parts) else "partial" if available else "blocked",
        **parts, gaps=gaps,
        trade_size_20=dict(
            blocker="trusted_trade_counts_unavailable", required_sessions=COUNT_DAYS,
            required_dates=[c.row.day for c in rows[-COUNT_DAYS:]],
            calendar_shortfall=max(0, COUNT_DAYS+1-len(rows)), high_minus_low=None,
        ),
    )


def _scope():
    return dict(
        version=VERSION, research_only=True, pit_verified=False, execution_eligible=False,
        diagnostic_only=True, tradability_verified=False, trade_count_input_available=False,
        status_covers=("amplitude_60", "apb_5", "apb_30", "mean_of_30_apb_5", "mean_of_30_apb_30"),
    )


def snapshot(db, ref, layers, release):
    results = [
        dict(**proof, **measurements(rows))
        for proof, rows in candles.candle_windows(db, ref, layers, release, VERSION)
    ]
    states = {r["status"] for r in results}
    return dict(
        **_scope(), as_of=ref.days[-1], release=release, start=ref.days[0],
        status=states.pop() if len(states) == 1 else "partial",
        calendar_sha256=market._digest(ref.days), layers=[p.parents[1].name for p in layers],
        results=results,
    )


def read(as_of: date, symbols: list[str], release: str | None = None) -> dict:
    return candles.read_window(
        as_of, symbols, release, history=WINDOW+1, build=snapshot, require_full_days=True,
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", required=True, type=date.fromisoformat)
    parser.add_argument("--symbol", required=True, action="append")
    parser.add_argument("--release-tag")
    args = parser.parse_args(argv)
    try:
        report = read(args.as_of, args.symbol, args.release_tag)
    except (duckdb.Error, OSError, ValueError, DecimalException) as exc:
        report = dict(
            **_scope(), as_of=args.as_of, status="blocked", results=[],
            reason=str(exc) if isinstance(exc, market.InputIssue) else type(exc).__name__,
        )
    print(json.dumps(report, default=str, sort_keys=True, allow_nan=False))
    return int(report["status"] == "blocked")


if __name__ == "__main__":
    raise SystemExit(main())
