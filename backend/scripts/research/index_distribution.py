"""Single-session price-index diagnostics over at most 60 consecutive sessions.

Describe close-to-close simple returns, directional ranges and the endpoint of
a repeated-median line. Use one price origin and never forecast another session.
"""

from collections import Counter
from datetime import date
from decimal import ROUND_HALF_UP, Context, Decimal, localcontext
from fractions import Fraction
from itertools import pairwise
from statistics import median

from scripts.research import index_range_strength as prices

VERSION = "index_distribution_v1"
HISTORY = 60
RETURNS = 20
SIEGEL = 20
ORDERS = range(2, 8)


def _calendar(db, venues, days):
    """Check explicit links only. Never infer sessions from a weekday gap."""
    records = db.execute("""
        SELECT exchange, trade_date, is_open, previous_trade_date, next_trade_date
        FROM market.trading_calendar
        WHERE exchange IN (SELECT unnest(?)) AND trade_date IN (SELECT unnest(?))
        ORDER BY ALL
    """, [list(venues), days]).fetchall()
    counts = Counter((e, d) for e, d, *_ in records)
    conflicts = {d for d in days if any(counts[e, d] != 1 for e in venues)}
    positions = {d: i for i, d in enumerate(days)}
    for _, day, is_open, prior, following in records:
        i = positions[day]
        if day.weekday() >= 5 or is_open is not True:
            conflicts.add(day)
        # Only the links on rows in this window are consulted. At an outer
        # boundary we can check direction and weekday, not actual adjacency.
        if prior is not None and (type(prior) is not date or prior >= day
                                  or prior.weekday() >= 5 or (i and prior != days[i-1])):
            conflicts.add(day)
        if following is not None and (type(following) is not date or following <= day
                                     or following.weekday() >= 5
                                     or (i+1 < len(days) and following != days[i+1])):
            conflicts.add(day)
    return conflicts, prices._digest([venues, days, records])


def _display(value: Fraction) -> str:
    # Significant digits preserve tiny seventh moments as well as large values.
    with localcontext(Context(prec=48, rounding=ROUND_HALF_UP)):
        return str(Decimal(value.numerator) / Decimal(value.denominator))


def _moments(rows: list[prices.OHLC]) -> dict:
    changes = [Fraction(b.close - a.close, a.close) for a, b in pairwise(rows)]
    return {str(k): _display(sum(r**k for r in changes) / RETURNS) for k in ORDERS}


def _ranges(rows: list[prices.OHLC]) -> dict:
    # Average daily ratios, not a ratio of cumulative price differences.
    up = sum(Fraction(r.high-r.open, r.open) for r in rows) / len(rows)
    down = sum(Fraction(r.open-r.low, r.open) for r in rows) / len(rows)
    return dict(up=_display(up), down=_display(down), spread=_display(up-down))


def _siegel(rows: list[prices.OHLC]) -> dict:
    closes = [r.close for r in rows]
    slope = median(
        median(Fraction(yj-yi, j-i) for j, yj in enumerate(closes) if i != j)
        for i, yi in enumerate(closes)
    )
    intercept = median(y - i*slope for i, y in enumerate(closes))
    endpoint = intercept + (SIEGEL-1)*slope
    return dict(
        slope_points_per_session=_display(slope / prices.POINT_SCALE),
        intercept_points=_display(intercept / prices.POINT_SCALE),
        endpoint_points=_display(endpoint / prices.POINT_SCALE),
    )


def _coverage(days, points, gaps):
    """Describe only the contiguous valid suffix of the requested sessions."""
    tail = []
    for _, row in points:
        if row is None:
            tail.clear()
        else:
            tail.append(row)

    def measure(count, calculate):
        start = days[-count] if len(days) >= count else None
        blockers = sorted(d for dates in gaps.values() for d in dates if not start or d >= start)
        return dict(
            required_sessions=count, window_start=start, blocking_dates=blockers,
            calendar_shortfall=max(0, count-len(days)),
            consecutive_shortfall=max(0, count-len(tail)),
            values=calculate(tail[-count:]) if len(tail) >= count else None,
        )

    return len(tail), measure


def _describe(days, points, gaps):
    count, measure = _coverage(days, points, gaps)
    return dict(
        status="ok" if count == HISTORY else "partial" if count else "blocked",
        consecutive_prices=count, raw_moments_20=measure(RETURNS+1, _moments),
        range_today=measure(1, _ranges), range_mean_60=measure(HISTORY, _ranges),
        siegel_20=measure(SIEGEL, _siegel),
    )


def read(
    as_of: date, symbols: list[str], release: str | None = None, *, main_market: bool = False,
) -> dict:
    report = prices._read(
        as_of, symbols, release, main_market=main_market, history=HISTORY,
        version=VERSION, describe=_describe, check_calendar=_calendar,
    )
    return dict(
        **report, return_basis="simple_close_to_close", moment_orders=list(ORDERS),
        centered=False, annualized=False, range_denominator="open",
        line_estimator="siegel_repeated_median", endpoint_ordinal=SIEGEL-1,
    )


def main(argv=None) -> int:
    return prices._cli(argv, description=__doc__, reader=read, version=VERSION)


if __name__ == "__main__":
    raise SystemExit(main())
