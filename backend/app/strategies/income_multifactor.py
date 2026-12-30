"""Cross-sectional stock selection on a single completed session, prior to sizing."""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal as D
from fractions import Fraction
from math import lcm
from typing import NamedTuple


class MarketFactors(NamedTuple):
    ret_1d: D | None
    volume_chg_1d: D | None
    ma_gap_5: D | None
    momentum_5: D | None
    reversal_5: D | None
    volatility_5: D | None
    volatility_20: D | None
    downside_volatility_20: D | None
    liquidity_20: D | None
    volume_stability_20: D | None
    momentum_20: D | None
    abnormal_volume_pressure: D | None
    max_drawdown_20: D | None
    momentum_60: D | None
    beta_60: D | None
    residual_volatility_60: D | None


@dataclass(frozen=True, slots=True)
class Company:
    symbol: str
    industry: str
    close: D
    annual_cash: tuple[D, D, D] | None
    factors: MarketFactors


# Signs specify preferred direction. Five-day momentum is the exact mirror of
# reversal. Sixty-day momentum is tested after the cut, never scored.
GROUPS = (
    (("yield_3y", 1), ("weaker_cash_growth", 1)),
    (
        ("max_drawdown_20", 1),
        ("volatility_5", -1),
        ("volatility_20", -1),
        ("downside_volatility_20", -1),
        ("residual_volatility_60", -1),
        ("abs_beta_60", -1),
    ),
    (
        ("liquidity_20", 1),
        ("volume_stability_20", 1),
        ("volume_chg_1d", -1),
        ("abnormal_volume_pressure", -1),
    ),
    (
        ("reversal_5", 1),
        ("peer_breadth_20", 1),
        ("abs_ret_1d", -1),
        ("ma_gap_5", -1),
        ("momentum_20", -1),
    ),
)
GROUP_SCALE = lcm(*map(len, GROUPS))
BASE = ("volatility_20", "liquidity_20", "yield_3y")


class Rank(NamedTuple):
    symbol: str
    groups: tuple[int, ...]
    base: int
    positive_trend: bool

    @property
    def score(self) -> int:
        return sum(self.groups)


@dataclass(frozen=True, slots=True)
class Result:
    eligible: int
    excluded: dict[str, int]
    ranked: tuple[Rank, ...]

    def shortlist(self, *, control: bool = False) -> tuple[Rank, ...]:
        order = sorted(self.ranked, key=lambda r: (r.base if control else r.score, r.symbol))
        return tuple(row for row in order[:16] if row.positive_trend)


def _twice_ranks(values, higher):
    """Zero is best. Use twice the average index of each tie, including rational yields."""
    result = [0] * len(values)
    order = sorted(range(len(values)), key=values.__getitem__, reverse=higher)
    i = 0
    while i < len(order):
        j = i + 1
        while j < len(order) and values[order[j]] == values[order[i]]:
            j += 1
        for pos in range(i, j):
            result[order[pos]] = i + j - 1
        i = j
    return result


def _cash(annual, close):
    if len(annual) != 3 or any(
        not isinstance(v, D) or not v.is_finite() or v <= 0 for v in (*annual, close)
    ):
        raise ValueError("expected three comparable positive payouts and a positive raw close")
    a, b, c = map(Fraction, annual)
    return (a + b + c) / (3 * Fraction(close)), min(b / a, c / b) - 1


def rank(companies: Iterable[Company]) -> Result:
    """Rank the full liquid pool. Peers are known before applying complete-case filters."""
    companies = tuple(companies)
    seen, counts, rising = set(), Counter(), Counter()
    for row in companies:
        if not row.symbol or row.symbol in seen:
            raise ValueError("missing or duplicate stock")
        seen.add(row.symbol)
        f = row.factors
        if any(x is not None and (not isinstance(x, D) or not x.is_finite()) for x in f):
            raise ValueError("factor inputs must be finite decimals")
        if f.momentum_20 is None:
            raise ValueError("missing 20-day return in the peer universe")
        if row.industry and row.industry != "unknown":
            counts[row.industry] += 1
            rising[row.industry] += int(f.momentum_20 > 0)

    complete, excluded = [], Counter()
    columns = {key: [] for group in GROUPS for key, _ in group}
    for row in companies:
        f = row.factors
        if row.annual_cash is None:
            excluded["no_cash_history"] += 1
            continue
        if None in f:
            excluded["incomplete_market_factors"] += 1
            continue
        others = counts[row.industry] - 1
        if others < 5:
            excluded["few_peers"] += 1
            continue
        if f.momentum_5.copy_negate() != f.reversal_5:
            raise ValueError("inconsistent momentum and reversal")
        if (
            f.liquidity_20 <= 0
            or f.volatility_20 <= 0
            or min(f.volatility_5, f.residual_volatility_60, f.downside_volatility_20) < 0
            or f.max_drawdown_20 > 0
            or f.volume_stability_20 > 0
        ):
            raise ValueError("inconsistent risk or liquidity observations")
        income, growth = _cash(row.annual_cash, row.close)
        up = rising[row.industry] - int(f.momentum_20 > 0)
        extra = dict(
            yield_3y=income,
            weaker_cash_growth=growth,
            abs_beta_60=f.beta_60.copy_abs(),
            abs_ret_1d=f.ret_1d.copy_abs(),
            peer_breadth_20=Fraction(up, others),
        )
        for key, values in columns.items():
            values.append(extra[key] if key in extra else getattr(f, key))
        complete.append((row.symbol, f.momentum_60 > 0))

    groups, baseline = [], [0] * len(complete)
    for group in GROUPS:
        points = [0] * len(complete)
        weight = GROUP_SCALE // len(group)
        for key, direction in group:
            ranks = _twice_ranks(columns[key], direction > 0)
            for i, value in enumerate(ranks):
                points[i] += weight * value
                if key in BASE:
                    baseline[i] += value
        groups.append(points)
    return Result(
        len(companies),
        dict(excluded),
        tuple(
            Rank(symbol, tuple(group[i] for group in groups), baseline[i], positive)
            for i, (symbol, positive) in enumerate(complete)
        ),
    )
