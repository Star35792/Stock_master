"""Retrospective RankIC diagnostics. Never changes factor eligibility or direction."""

from datetime import date
from decimal import Decimal

from app.factors.rank_ic import mean, standard_deviation
from app.repositories.research_monitoring import Profile, read_profiles

# Fixed research hypotheses, matching IC_ALIGNED_SPECS and the signed value
# transforms. Do not infer a factor direction from the window under review.
DIRECTIONS = {
    "momentum_20": -1,
    "momentum_60": -1,
    "volatility_20": -1,
    "downside_volatility_20": -1,
    "liquidity_20": -1,
    "max_drawdown_20": 1,
    "volume_stability_20": 1,
    "value_earnings_yield": 1,
    "value_pb_mrq": 1,
}


def _stats(values: list[Decimal | None], expected: int, sign: int | None) -> dict:
    valid = [v for v in values if v is not None]
    result = {
        "count": len(valid),
        "expected": expected,
        "status": "insufficient_evidence",
        "mean": None,
        "ir": None,
        "positive_rate": None,
        "aligned_rate": None,
    }
    if len(valid) != expected or not valid:
        return result
    avg = mean(valid)
    sd = None if min(valid) == max(valid) else standard_deviation(valid)
    result["mean"] = avg
    result["positive_rate"] = Decimal(sum(v > 0 for v in valid)) / expected
    if sign is not None:
        result["aligned_rate"] = Decimal(sum(sign * v > 0 for v in valid)) / expected
    if sd and avg is not None:
        result.update(status="ok", ir=avg / sd)
    return result


def assess(
    name: str,
    version: str,
    rows: list[Profile],
    calendar: list[date],
    direction: int | None = None,
) -> dict:
    """Apply a one-session embargo, not a claim of historical PIT availability."""
    sign = direction if direction is not None else DIRECTIONS.get(name)
    result = {
        "factor_name": name,
        "factor_version": version,
        "direction": sign,
        "direction_source": "explicit" if direction else ("research_preset" if sign else None),
        "status": "insufficient_evidence",
        "reasons": [],
        "recent": [],
        "evidence_eligibility": sorted({row.eligibility for row in rows}),
        "code_versions": sorted({row.code_version for row in rows}),
    }
    values = {row.trade_date: row.rank_ic for row in rows}
    mature = calendar[:-1]
    if not values or not values.keys() <= set(mature) or len(values) != len(rows):
        result["reasons"].append("invalid_calendar_or_duplicate")
        return result
    end = mature.index(max(values))
    days = mature[mature.index(min(values)) : end + 1]
    result.update(
        first_date=days[0],
        profile_date=days[-1],
        nominal_next_session=calendar[end + 1],
        lag_sessions=len(mature) - end - 1,
        recent=[{"trade_date": d, "rank_ic_1d": values.get(d)} for d in days[-20:]],
    )
    if len(result["code_versions"]) != 1:
        result["reasons"].append("mixed_code_versions")
        return result

    series = [values.get(day) for day in days]
    baseline = _stats(series, len(series), sign)
    recent = _stats(series[-60:], 60, sign)
    longer = _stats(series[-120:], 120, sign)
    result.update(baseline=baseline, rolling_60=recent, rolling_120=longer)
    reasons = result["reasons"]
    if sign is None:
        reasons.append("unknown_direction")
    if any(s["count"] != s["expected"] for s in (baseline, recent, longer)):
        reasons.append("incomplete_window")
    elif any(s["ir"] is None for s in (baseline, recent, longer)):
        reasons.append("zero_variance")
    if reasons:
        return result
    if recent["mean"] * baseline["mean"] < 0:
        reasons.append("mean_sign_flip")
    if abs(recent["ir"]) * 2 < abs(baseline["ir"]):
        reasons.append("ir_drop_over_50pct")
    if recent["aligned_rate"] < Decimal("0.45"):
        reasons.append("aligned_rate_below_45pct")
    result["status"] = ("stable", "decaying", "failed")[min(len(reasons), 2)]
    return result


def factor_decay_report(
    cutoff: date,
    factor_name: str | None = None,
    factor_version: str | None = None,
    direction: int | None = None,
) -> dict:
    if direction is not None and (direction not in (1, -1) or not factor_name):
        raise ValueError("Direction requires one factor name and a sign of +1 or -1")
    days, groups = read_profiles(cutoff, factor_name, factor_version)
    factors = [
        assess(name, version, rows, days, direction) for (name, version), rows in groups.items()
    ]
    return {
        "method": "factor_decay_v1",
        "research_only": True,
        "pit_verified": False,
        "source": "factor.factor_profile.rank_ic_1d",
        "requested_as_of": cutoff,
        "calendar_end": days[-1] if days else None,
        "nominal_profile_cutoff": days[-2] if len(days) >= 2 else None,
        "limitations": [
            "current_snapshot",
            "next_symbol_bar_can_be_delayed",
            "value_pb_mrq_look_ahead",
        ],
        "factors": factors,
        "reason": None if factors else "no_matching_profiles",
    }
