"""Causal trend descriptions of one settled price-index observation. No trading states."""

from datetime import date
from fractions import Fraction
from itertools import groupby, pairwise
from math import isqrt

from scripts.research import index_range_strength as prices
from scripts.research.index_distribution import _calendar, _coverage, _display

VERSION = "index_trend_v1"
HISTORY, DIRECTION = 60, 20
ALPHA = Fraction(1, 20)
HULL, LAG = 50, 3
ROOT = isqrt(HULL)
LINES = {"jaw": (13, 8), "teeth": (8, 5), "lips": (5, 3)}


def _close(rows):
    return [Fraction(p.close, prices.POINT_SCALE) for p in rows]


def _runs(rows):
    steps = [(b.close > a.close) - (b.close < a.close) for a, b in pairwise(rows)]
    runs = [sign * len(list(items)) for sign, items in groupby(steps) if sign]
    return dict(
        up=steps.count(1), down=steps.count(-1), unchanged=steps.count(0),
        net_steps=sum(steps), signed_runs=runs, squared_lengths=sum(x*x for x in runs),
    )


def _low_lag(rows):
    # Initialize on the first two closes of exactly this 60-session window.
    a = ALPHA
    values = _close(rows)
    older, last = values[:2]
    for i in range(2, len(values)):
        current = (
            (a-a*a/4)*values[i] + (a*a/2)*values[i-1] - (a-3*a*a/4)*values[i-2]
            + 2*(1-a)*last - (1-a)**2*older
        )
        older, last = last, current
    return dict(
        alpha=_display(a), previous_points=_display(older), current_points=_display(last),
        change_points=_display(last-older), close_minus_line_points=_display(values[-1]-last),
    )


def _wma(values):
    n = len(values)
    return 2 * sum(i*x for i, x in enumerate(values, 1)) / (n*(n+1))


def _hull(values):
    parts = []
    for end in range(len(values)-ROOT+1, len(values)+1):
        parts.append(2*_wma(values[end-HULL//2:end]) - _wma(values[end-HULL:end]))
    return _wma(parts)


def _hull_change(rows):
    values = _close(rows)
    current, prior = _hull(values), _hull(values[:-LAG])
    valid = current > 0 and prior > 0
    return dict(
        current_points=_display(current), prior_points=_display(prior), lag_sessions=LAG,
        ratio=_display(current/prior) if valid else None,
        ratio_blocker=None if valid else "nonpositive_filtered_level",
    )


def _delayed(rows, lag):
    past = _close(rows[:-lag])
    return dict(period=len(past), lag_sessions=lag, points=_display(sum(past)/len(past)))


def _describe(days, points, gaps):
    count, measure = _coverage(days, points, gaps)
    lines = {}
    for key, (period, lag) in LINES.items():
        part = measure(period+lag, lambda rows, shift=lag: _delayed(rows, shift))
        part["last_contributing_date"] = days[-lag-1] if part["values"] else None
        lines[key] = part
    hull = measure(HULL+ROOT-1+LAG, _hull_change)
    complete = count == HISTORY and not hull["values"]["ratio_blocker"]
    return dict(
        status="ok" if complete else "partial" if count >= min(a+b for a, b in LINES.values())
        else "blocked", consecutive_prices=count, delayed_averages=lines,
        direction_20=measure(DIRECTION+1, _runs), low_lag_60=measure(HISTORY, _low_lag),
        hull_50=hull,
    )


def read(
    as_of: date, symbols: list[str], release: str | None = None, *, main_market: bool = False,
) -> dict:
    report = prices._read(
        as_of, symbols, release, main_market=main_market, history=HISTORY,
        version=VERSION, describe=_describe, check_calendar=_calendar,
    )
    for row in report["results"]:
        # The shared source digest serializes decimals as text. Include
        # validation failures so a numeric column read as text is distinct.
        row["inputs_sha256"] = prices._digest([
            row["inputs_sha256"], row.get("reason"), row.get("gaps"),
        ])
    return report


def main(argv=None) -> int:
    return prices._cli(argv, description=__doc__, reader=read, version=VERSION)


if __name__ == "__main__":
    raise SystemExit(main())
