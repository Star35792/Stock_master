"""Ex-post market diagnostics. No benchmark observations enter target selection."""

from collections import Counter
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from itertools import pairwise

from scripts.research.replay_dynamic_stock_pool import digest

INDEX = "000300.SH"


@dataclass(frozen=True)
class MarketSeries:
    days: tuple[date, ...]
    levels: tuple[Decimal, ...]
    evidence: dict

    def __post_init__(self):
        if (
            len(self.days) < 2
            or tuple(sorted(set(self.days))) != self.days
            or len(self.levels) != len(self.days)
            or any(not x or not x.is_finite() or x <= 0 for x in self.levels)
        ):
            raise ValueError("invalid market series or calendar")

    def summary(self):
        return dict(
            **self.evidence,
            sessions=len(self.days),
            levels_sha256=digest(list(zip(self.days, self.levels, strict=True))),
            start=self.days[0],
            end=self.days[-1],
            total=self.levels[-1] / self.levels[0] - 1,
        )


def load_markets(con, days):
    """Read the separately identified control index and a diagnostic stock average.

    The first close of each independent account is its anchor. A subsequent
    window starts from the *previous* close, exactly as in continuous_summary.
    """
    grid = tuple(days)
    if len(grid) < 2 or grid != tuple(sorted(set(grid))):
        raise ValueError("invalid market calendar")
    rows = con.execute(
        """
        SELECT trade_date, close, source_name, selected_raw_id
        FROM control.market.daily_bar
        WHERE symbol=? AND security_type='index' AND adjust_type='none'
          AND trade_date BETWEEN ? AND ? AND quality_status='trusted'
          AND is_suspect IS FALSE AND is_suspended IS FALSE
        ORDER BY trade_date
        """,
        [INDEX, grid[0], grid[-1]],
    ).fetchall()
    if tuple(r[0] for r in rows) != grid or any(not r[2] or not r[3] for r in rows):
        raise ValueError("incomplete, duplicate or untraceable price index")
    price = MarketSeries(
        grid,
        tuple(r[1] for r in rows),
        dict(
            symbol=INDEX,
            kind="price_close_to_close",
            sources=dict(Counter(r[2] for r in rows)),
            observations_sha256=digest(rows),
        ),
    )
    # ret_1d requires two adjacent trusted stock observations in the same
    # adjustment segment. Count missing next closes against yesterday's pool.
    # This equal-weight daily diagnostic is not an investable portfolio.
    sample = con.execute(
        """
        SELECT trade_date, count(*), count(ret_1d), sum(ret_1d)
        FROM panel WHERE trade_date BETWEEN ? AND ? GROUP BY 1 ORDER BY 1
        """,
        [grid[0], grid[-1]],
    ).fetchall()
    if tuple(r[0] for r in sample) != grid:
        raise ValueError("stock panel calendar mismatch")
    levels = [Decimal(1)]
    eligible = observed = 0
    for previous, (_, _, count, total) in pairwise(sample):
        if not 0 < count <= previous[1] or total is None:
            raise ValueError("invalid paired stock sample")
        eligible += previous[1]
        observed += count
        levels.append(levels[-1] * (1 + total / count))
    broad = MarketSeries(
        grid,
        tuple(levels),
        dict(
            kind="matched_daily_stock_mean_adjusted_no_cost",
            eligible=eligible,
            observed=observed,
            missing=eligible - observed,
            observations_sha256=digest(sample),
        ),
    )
    return {"csi300": price, "stock_mean": broad}


def _daily_stats(nav, levels):
    returns = [(b / a - 1, d / c - 1) for (a, b), (c, d) in
               zip(pairwise(nav), pairwise(levels), strict=True)]
    n = len(returns)
    if not n:
        raise ValueError("no paired daily returns")
    mx = sum(x for x, _ in returns) / n
    my = sum(y for _, y in returns) / n
    xx = sum((x - mx) ** 2 for x, _ in returns)
    yy = sum((y - my) ** 2 for _, y in returns)
    xy = sum((x - mx) * (y - my) for x, y in returns)
    result = dict(
        observations=n,
        beta=xy / yy if yy else None,
        correlation=xy / (xx * yy).sqrt() if xx and yy else None,
        opposite_days=sum(x * y < 0 for x, y in returns),
        flat_market_days=sum(not y for _, y in returns),
    )
    for side, sign in (("up", 1), ("down", -1)):
        pairs = [(x, y) for x, y in returns if sign * y > 0]
        result[side] = dict(
            days=len(pairs),
            mean_strategy=sum(x for x, _ in pairs) / len(pairs) if pairs else None,
            mean_market=sum(y for _, y in pairs) / len(pairs) if pairs else None,
        )
    return result


def alignment(points, windows, market):
    """Compare realized end-of-day wealth, including each refit's first P&L."""
    if (
        tuple(p.trade_date for p in points) != market.days
        or tuple(d for w in windows for d in w.days) != market.days
        or any(not w.days for w in windows)
    ):
        raise ValueError("unpaired equity and market calendars")
    nav = [p.total_equity for p in points]
    if any(not v.is_finite() or v <= 0 for v in nav):
        raise ValueError("invalid account wealth")
    levels = market.levels
    periods = []
    stop = 0
    for w in windows:
        anchor = max(0, stop - 1)
        stop += len(w.days)
        x = nav[stop - 1] / nav[anchor] - 1
        y = levels[stop - 1] / levels[anchor] - 1
        periods.append(dict(
            start=w.days[0], end=w.days[-1], anchor=market.days[anchor],
            strategy=x, market=y, difference=x - y, opposite=x * y < 0,
        ))
    return dict(
        **_daily_stats(nav, levels),
        opposite_windows=sum(row["opposite"] for row in periods),
        up_windows=sum(row["market"] > 0 for row in periods),
        losses_in_up_windows=sum(row["market"] > 0 > row["strategy"] for row in periods),
        periods=periods,
    )
