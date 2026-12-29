"""Trailing, single-close stock diagnostics. No forward labels or portfolio logic.

Method references: QuantsPlaybook 3c8f9fbd26d758cf6f27b96ea0144f20b4d93a39,
B-因子构建类/高质量动量因子选股 and 开源量化评论（91）. Local definitions
use relative MA dispersion, separate native/proxy ratios and no weights.
"""

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Context, Decimal, localcontext
from itertools import pairwise

WINDOWS = (1, 5, 10, 20, 60, 120)
HISTORY = max(WINDOWS)
MOMENTUM = 60
CONTEXT = Context(prec=48, rounding=ROUND_HALF_UP)
UNIT = Decimal("0.000000000001")


@dataclass(frozen=True)
class Distribution:
    kind: str
    cash: Decimal | None = None
    bonus: Decimal | None = None
    transfer: Decimal | None = None
    rights: Decimal | None = None
    price: Decimal | None = None
    split: Decimal | None = None
    source: str = ""
    record_date: date | None = None


@dataclass(frozen=True)
class Observation:
    """One actual exchange session, including days with no usable stock bar."""

    day: date
    close: Decimal | None = None
    volume: Decimal | None = None
    amount: Decimal | None = None
    turnover_pct: Decimal | None = None
    matched_shares: Decimal | None = None
    distributions: tuple[Distribution, ...] = ()
    blocked: str | None = None
    proxy_issue: str | None = None


def _valid(value: Decimal | None, *, allow_zero: bool = False) -> bool:
    return isinstance(value, Decimal) and value.is_finite() and (
        value >= 0 if allow_zero else value > 0
    )


def valid_source(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def adjustment_terms(row: Observation, previous: Decimal) -> tuple[Decimal, Decimal] | None:
    """Return the numerator and denominator separately for exact price comparisons."""
    events = row.distributions
    if not events:
        return Decimal(1), Decimal(1)
    if len(events) != 1:
        return None
    event = events[0]
    if not valid_source(event.source) or (event.record_date and event.record_date >= row.day):
        return None
    amounts = event.cash, event.bonus, event.transfer, event.rights, event.price
    if event.split is not None or any(
        x is not None and not _valid(x, allow_zero=True) for x in amounts
    ):
        return None
    cash, bonus, transfer, rights, price = (x or Decimal(0) for x in amounts)
    components = {
        "cash_dividend": cash,
        "bonus_share": bonus,
        "transfer_share": transfer,
        "rights_issue": rights,
    }
    active = [name for name, value in components.items() if value > 0]
    if not active or event.kind != (active[0] if len(active) == 1 else "mixed"):
        return None
    denominator = previous - cash + price * rights
    if bool(rights) != bool(price) or denominator <= 0:
        return None
    return previous * (1 + bonus + transfer + rights), denominator


def _multiplier(row: Observation, previous: Decimal) -> Decimal | None:
    terms = adjustment_terms(row, previous)
    return terms[0] / terms[1] if terms else None


def _std(xs: list[Decimal]) -> Decimal:
    mean = sum(xs) / len(xs)
    return (sum((x - mean) ** 2 for x in xs) / (len(xs) - 1)).sqrt()


def _rounded(x: Decimal) -> Decimal:
    return x.quantize(UNIT) or Decimal(0)


def _convergence(xs: list[Decimal]) -> Decimal | None:
    """Use the coefficient of variation across means to remove unit/price effects."""
    if len(xs) < HISTORY:
        return None
    averages = [sum(xs[-n:]) / n for n in WINDOWS]
    level = sum(averages) / len(averages)
    return _rounded(-(1 + _std(averages) / level).ln()) if level else None


def _momentum(prices: list[Decimal], changes: list[Decimal]) -> dict:
    up, down = sum(x > 0 for x in changes), sum(x < 0 for x in changes)
    change = _rounded(prices[-1] / prices[0] - 1)
    direction = (change > 0) - (change < 0)
    return {
        "change_60": change,
        "up": up,
        "down": down,
        "flat": MOMENTUM - up - down,
        "information_discreteness": _rounded(Decimal(direction * (down - up)) / MOMENTUM),
    }


def indicators(rows: list[Observation]) -> dict:
    """Use one row per calendar day, ascending. A missing session must have a blank row."""
    if not rows or len(rows) > HISTORY or any(a.day >= b.day for a, b in pairwise(rows)):
        raise ValueError("Expected 1 to 120 unique ascending exchange sessions")
    with localcontext(CONTEXT):
        return _calculate(rows)


def _calculate(rows: list[Observation]) -> dict:
    series: dict[str, list[Decimal]] = {
        "adjusted_close": [], "volume": [], "amount": [],
        "native_turnover": [], "turnover_proxy": [],
    }
    gaps: dict[str, list[date]] = {}

    def reset(field: str, reason: str, day: date) -> None:
        series[field].clear()
        gaps.setdefault(reason, []).append(day)

    previous = None
    scale = Decimal(1)
    for row in rows:
        error = row.blocked
        if not error and not _valid(row.close):
            error = "invalid_close"
        if not error and (not _valid(row.volume) or not _valid(row.amount)):
            error = "invalid_volume_or_amount"
        if error:
            gaps.setdefault(error, []).append(row.day)
            for values in series.values():
                values.clear()
            previous, scale = None, Decimal(1)
            continue
        if previous is not None:
            factor = _multiplier(row, previous)
            if factor is None:
                reset("adjusted_close", "ambiguous_distribution", row.day)
                scale = Decimal(1)
            else:
                scale *= factor
        # An unadjustable boundary blocks crossing it. Today's raw close still
        # starts a new path, with no use of yesterday's close in future changes.
        series["adjusted_close"].append(row.close * scale)
        previous = row.close
        series["volume"].append(row.volume)
        series["amount"].append(row.amount)
        pct = row.turnover_pct
        if _valid(pct, allow_zero=True) and pct <= 100:
            series["native_turnover"].append(pct / 100)
        else:
            reason = "missing_turnover_pct" if pct is None else "invalid_turnover_pct"
            reset("native_turnover", reason, row.day)
        if row.proxy_issue or not _valid(row.matched_shares):
            reset("turnover_proxy", row.proxy_issue or "invalid_share_count", row.day)
        elif row.volume > row.matched_shares:
            reset("turnover_proxy", "volume_above_matched_shares", row.day)
        else:
            series["turnover_proxy"].append(row.volume / row.matched_shares)

    prices = series["adjusted_close"][-(MOMENTUM + 1):]
    # Remove ex-date arithmetic dust before counting unchanged prices.
    changes = [_rounded(b / a - 1) for a, b in pairwise(prices)]
    if len(series["native_turnover"]) == HISTORY and not any(series["native_turnover"]):
        gaps["zero_turnover_scale"] = [rows[-1].day]
    return {
        "contiguous_sessions": {k: len(v) for k, v in series.items()},
        "gaps": gaps,
        "convergence_120": {k: _convergence(v) for k, v in series.items()},
        "momentum_60": _momentum(prices, changes) if len(changes) == MOMENTUM else None,
        "max_daily_change_20": max(changes[-20:]) if len(changes) >= 20 else None,
        "turnover_std_60": {
            k: _rounded(_std(v[-MOMENTUM:])) if len(v) >= MOMENTUM else None
            for k, v in series.items() if k in ("native_turnover", "turnover_proxy")
        },
    }
