"""Post-replay close-to-close metrics for one complete, unleveraged cash account."""

from collections.abc import Sequence
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal as D, DecimalException, localcontext
from functools import lru_cache

VERSION = "mixed_account_metrics_v1"
YEAR = D(252)
CALENDAR_YEAR = D("365.25")
ALT_RATE = D("0.02")


@lru_cache(maxsize=8)
def _calendar(days: tuple[date, ...]):
    """The caller verifies exchange sessions. Only cache immutable calendar boundaries."""
    months, years = [], []
    previous = None
    for i, day in enumerate(days):
        if previous is not None and day <= previous:
            raise ValueError("expected strictly ordered trading dates")
        if previous is not None:
            if previous.year != day.year:
                years.append(i-1)
            if previous.year != day.year or previous.month != day.month:
                months.append(i-1)
        previous = day
    return (*months, len(days)-1), (*years, len(days)-1)


def _periods(days, equity):
    month_ends, year_ends = _calendar(days)
    years = []
    start = 0
    for end in year_ends:
        opening = equity[start-1] if start else equity[0]
        years.append(dict(
            year=days[end].year, start=str(days[start]), end=str(days[end]), sessions=end-start+1,
            total=equity[end]/opening-1,
        ))
        start = end+1
    # Both edge months may be stubs. Interior zero-return months stay in the denominator.
    count = max(0, len(month_ends)-2)
    wins = sum(equity[month_ends[i]] > equity[month_ends[i-1]] for i in range(1, count+1))
    return dict(
        years=years, full_months=count, winning_months=wins,
        excluded_edge_months=len(month_ends)-count,
        monthly_win_rate=D(wins)/count if count else None,
    )


def _drawdown(days, equity):
    """Use the latest equal high and first deepest trough. Count underwater closes only."""
    peak = span = longest = 0
    worst = D()
    top = bottom = None
    for i, value in enumerate(equity):
        if value >= equity[peak]:
            peak, span = i, 0
            continue
        span += 1
        longest = max(longest, span)
        depth = value/equity[peak]-1
        if depth < worst:
            worst, top, bottom = depth, peak, i
    recovery = None
    if bottom is not None:
        recovery = next((
            str(days[i]) for i in range(bottom+1, len(days)) if equity[i] >= equity[top]
        ), None)
    return dict(
        drawdown=worst, peak_date=str(days[top]) if top is not None else None,
        trough_date=str(days[bottom]) if bottom is not None else None,
        recovery_date=recovery, longest_underwater_days=longest, ongoing_underwater_days=span,
    )


def _risk(days, equity):
    """Daily population moments include the first zero. Worst day needs two real closes."""
    n = len(days)
    daily = [D()]
    worst = None
    losses = D()
    for i in range(1, n):
        r = equity[i]/equity[i-1]-1
        daily.append(r)
        if worst is None or r < daily[worst]:
            worst = i
        if r < 0:
            losses += r*r
    average = sum(daily, D())/n
    annual_mean = average*YEAR
    centred = (r-average for r in daily)
    sigma = (sum((v*v for v in centred), D())*YEAR/n).sqrt()
    downside = (losses*YEAR/n).sqrt()
    return dict(
        annual_vol=sigma, downside_vol=downside,
        sharpe=annual_mean/sigma if sigma else None,
        sharpe_2pct=(annual_mean-ALT_RATE)/sigma if sigma else None,
        sortino=annual_mean/downside if downside else None,
        worst_day=daily[worst] if worst is not None else None,
        worst_day_date=str(days[worst]) if worst is not None else None,
    )


def summarize(
    days: Sequence[date], equity: Sequence[D], invested: Sequence[D], *, initial: D = D(50000),
) -> dict:
    """Include waiting cash days. Equity includes receivables, invested is securities only.

    Use verified complete calendars with no external flows. The first close is all cash
    at initial capital. Encode the returned ratios and ISO dates with json.dumps(default=str).
    """
    if (
        not all(isinstance(x, Sequence) for x in (days, equity, invested))
        or not days or len(days) != len(equity) or len(days) != len(invested)
        or not isinstance(initial, D) or not initial.is_finite() or initial <= 0
    ):
        raise ValueError("invalid account dimensions or initial capital")
    days = tuple(days)
    if any(type(day) is not date for day in days):
        raise ValueError("expected trading dates without timestamps")
    with localcontext(prec=28, rounding=ROUND_HALF_EVEN):
        try:
            flat = 0
            exposure = D()
            for value, held in zip(equity, invested, strict=True):
                if (
                    not isinstance(value, D) or not value.is_finite() or value <= 0
                    or not isinstance(held, D) or not held.is_finite() or not 0 <= held <= value
                ):
                    raise ValueError("invalid closing equity or invested value")
                exposure += held/value
                flat += not held
            if equity[0] != initial or invested[0]:
                raise ValueError("first close must hold only the initial cash")
            periods = _periods(days, equity)
            elapsed = (days[-1]-days[0]).days
            gross = equity[-1]/initial
            cagr = gross**(CALENDAR_YEAR/elapsed)-1 if elapsed else None
            path = _drawdown(days, equity)
            fall = -path["drawdown"]
            return dict(
                observations=len(days), calendar_days=elapsed, final=equity[-1],
                total=gross-1, cagr=cagr, calmar=cagr/fall if fall and cagr is not None else None,
                exposure=exposure/len(days), flat_days=flat,
                **periods, **path, **_risk(days, equity),
            )
        except DecimalException as exc:
            raise ValueError("account outside the supported numeric range") from exc
