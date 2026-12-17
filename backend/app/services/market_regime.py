"""Descriptive market states from historical unadjusted stock bars."""

from collections import deque
from collections.abc import Sequence
from dataclasses import asdict
from datetime import date
from decimal import Decimal

from app.factors.rank_ic import mean, standard_deviation
from app.repositories.research_monitoring import RETURN_SCALE, MarketDay, read_market

DIMENSIONS = {
    "liquidity": ("amount_ma5_ma20", "volume_ma5_ma20"),
    "disagreement": ("return_dispersion", "advance_decline_balance"),
    "breadth": ("above_ma20", "above_ma60", "net_highs20"),
}
LOOKBACK = 250
HISTORY = LOOKBACK - 1 + 60 - 1
THRESHOLD = Decimal("0.5")


def _activity(values: list[Decimal | None]) -> Decimal | None:
    if len(values) == 20 and None not in values:
        total = sum(values)
        if total > 0:
            return 4 * sum(values[-5:]) / total
    return None


def _indicators(days: Sequence[MarketDay]) -> dict[str, Decimal | None]:
    day = days[-1]
    dispersion = None
    if day.returns > 1:
        variance = Decimal(day.return_squares * day.returns - day.return_sum**2)
        dispersion = variance.sqrt() / (day.returns * RETURN_SCALE)
    movers = day.up + day.down
    return {
        "amount_ma5_ma20": _activity([d.amount for d in days]),
        "volume_ma5_ma20": _activity([d.volume for d in days]),
        "return_dispersion": dispersion,
        "advance_decline_balance": (
            1 - Decimal(abs(day.up - day.down)) / movers if movers else None
        ),
        "above_ma20": Decimal(day.above20) / day.samples20 if day.samples20 else None,
        "above_ma60": Decimal(day.above60) / day.samples60 if day.samples60 else None,
        "net_highs20": (Decimal(day.highs - day.lows) / day.samples20 if day.samples20 else None),
    }


def _standardize(window: deque) -> dict:
    value = window[-1]
    stats = {"value": value, "z": None, "percentile": None}
    if len(window) != LOOKBACK or None in window:
        stats["reason"] = "incomplete_window"
        return stats
    values = list(window)
    sd = None if min(values) == max(values) else standard_deviation(values)
    if not sd:
        stats["reason"] = "zero_variance"
        return stats
    stats["z"] = (value - mean(values)) / sd
    stats["percentile"] = Decimal(sum(v <= value for v in values)) / LOOKBACK
    return stats


def _dimension(metrics: dict, keys: tuple[str, ...]) -> dict:
    scores = [metrics[k]["z"] for k in keys]
    if None in scores:
        return {"score": None, "state": None}
    score = mean(scores)
    state = "up" if score > THRESHOLD else "down" if score < -THRESHOLD else "neutral"
    return {"score": score, "state": state}


def classify_days(days: list[MarketDay], start: date | None = None) -> list[dict]:
    """Preserve calendar gaps both in the raw indicators and the z-score windows."""
    windows = {k: deque(maxlen=LOOKBACK) for keys in DIMENSIONS.values() for k in keys}
    result = []
    first_bar = next((i for i, d in enumerate(days) if d.stocks), len(days))
    for i, day in enumerate(days):
        if i < first_bar and (start is None or day.trade_date < start):
            continue
        raw = _indicators(days[max(0, i - 19) : i + 1])
        for key, value in raw.items():
            windows[key].append(value)
        if start and day.trade_date < start:
            continue
        metrics = {k: _standardize(w) for k, w in windows.items()}
        dimensions = {k: _dimension(metrics, keys) for k, keys in DIMENSIONS.items()}
        states = [d["state"] for d in dimensions.values()]
        status = "ok"
        if not day.stocks:
            status = "missing_market_data"
        elif i - first_bar < HISTORY:
            status = "warmup"
        elif None in states:
            status = "insufficient_evidence"
        counts = asdict(day)
        for key in ("trade_date", "return_sum", "return_squares"):
            counts.pop(key)
        result.append(
            {
                "trade_date": day.trade_date,
                "status": status,
                "regime": "/".join(states) if status == "ok" else None,
                "market": counts,
                "indicators": metrics,
                "dimensions": dimensions,
            }
        )
    return result


def market_regime_report(
    start: date | None,
    end: date,
    release: str | None = None,
) -> dict:
    if start is not None and start > end:
        raise ValueError("start date must not follow end date")
    tag, days = read_market(start, end, HISTORY, release)
    series = classify_days(days, start)
    return {
        "method": "market_regime_v1",
        "research_only": True,
        "warm_release": tag,
        "source": "market.daily_bar + control tail",
        "universe": "trusted active stock / none",
        "calendar": "SH",
        "coverage_verified": False,
        "pit_verified": False,
        "turnover_proxy": "volume_ma5_ma20_not_free_float_turnover",
        "requested_start": start,
        "requested_end": end,
        "last_market_date": next((d.trade_date for d in reversed(days) if d.stocks), None),
        "latest": series[-1] if series else None,
        "last_classified_date": next(
            (r["trade_date"] for r in reversed(series) if r["status"] == "ok"),
            None,
        ),
        "reason": None if series else "no_sessions_or_data_in_range",
        "series": series,
    }
