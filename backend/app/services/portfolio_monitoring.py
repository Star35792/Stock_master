"""One-day portfolio risk diagnostics. No trade or eligibility side effects."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal
from itertools import combinations

import duckdb

from app.config.settings import settings
from app.factors.rank_ic import correlation, mean, standard_deviation
from app.portfolio.style_risk import compute_returns
from app.repositories import portfolio_monitoring as repo
from app.repositories.research_monitoring import warm_market
from app.repositories.warm_layer import WarmLayerStore
from app.services.release import ReleaseService
from app.utils.symbol import symbol_exchange

ZERO = Decimal(0)
HORIZON = 60
# Standard normal loss quantile and conditional tail mean phi(z)/(1-alpha).
NORMAL = {
    95: (Decimal("1.6448536269514727"), Decimal("2.0627128075074257")),
    99: (Decimal("2.3263478740408408"), Decimal("2.665214220345807")),
}


@dataclass(frozen=True)
class Allocation:
    source: str
    source_id: int | None
    as_of: date
    weights: dict[str, Decimal]
    cash: Decimal

    def __post_init__(self):
        if not self.cash.is_finite() or self.cash < 0:
            raise ValueError("Expected non-negative cash")
        for symbol, weight in self.weights.items():
            if (
                not weight.is_finite()
                or weight <= 0
                or symbol_exchange(symbol)
                not in {
                    "SH",
                    "SZ",
                    "BJ",
                }
            ):
                raise ValueError(f"Invalid symbol or weight: {symbol}")
        if abs(sum(self.weights.values(), self.cash) - 1) > Decimal("1e-20"):
            raise ValueError("Weights including cash must sum to one")


def load_allocation(db, source: str, key: int) -> Allocation:
    (day, nav, cash), rows = repo.position_rows(db, source, key)
    if nav <= 0 or cash < 0:
        raise ValueError("Invalid account equity or cash")
    weights = {}
    for symbol, qty, price, stored, *evidence in rows:
        if qty == 0 and source == "plan" and stored == 0:
            continue
        if qty <= 0 or price is None or price <= 0 or symbol in weights:
            raise ValueError(f"Invalid or duplicate position: {symbol}")
        value = (qty * price).quantize(Decimal("0.0001"), rounding=ROUND_HALF_EVEN)
        if source == "plan":
            if abs(stored - value / nav) > Decimal("1e-10"):
                raise ValueError(f"Plan weight mismatch: {symbol}")
        elif stored != value or evidence not in (
            [day, "none", "trusted", False],
            [day, "none", "manual_fixed", False],
        ):
            raise ValueError(f"Invalid paper valuation or quote date: {symbol}")
        weights[symbol] = value / nav
    return Allocation(source, key, day, weights, cash / nav)


def tail_metrics(returns: list[Decimal]) -> dict:
    """Positive denotes loss. Empirical ES integrates fractional tail mass."""
    losses = sorted((-r for r in returns), reverse=True)
    center = mean(losses)
    sd = ZERO if losses[0] == losses[-1] else standard_deviation(losses)
    results = {}
    for level, (z, tail_mean) in NORMAL.items():
        mass = Decimal(len(losses) * (100 - level)) / 100
        whole = int(mass)
        var = losses[whole]
        es = (sum(losses[:whole], ZERO) + (mass - whole) * var) / mass
        results[str(level)] = {
            "historical": {"var": var, "es": es, "tail_sample_mass": mass},
            "normal": {"var": center + z * sd, "es": center + tail_mean * sd},
            "less_than_one_tail_observation": mass < 1,
        }
    return results


def portfolio_statistics(weights: dict[str, Decimal], returns: dict[str, list[Decimal]]) -> dict:
    if set(returns) != set(weights) or any(len(v) != HORIZON for v in returns.values()):
        raise ValueError("Need 60 aligned returns for every position")
    flat = {s for s, v in returns.items() if min(v) == max(v)}
    pairs = []
    for a, b in combinations(sorted(weights), 2):
        value = None if a in flat or b in flat else correlation(returns[a], returns[b])
        pairs.append({"left": a, "right": b, "correlation": value})
    valid = [p["correlation"] for p in pairs if p["correlation"] is not None]
    daily = [sum(w * returns[s][i] for s, w in weights.items()) for i in range(HORIZON)]
    return {
        "status": "ok",
        "observations": HORIZON,
        "correlations": {
            "pairs": pairs,
            "mean": mean(valid),
            "max": max(valid, default=None),
            "constant_symbols": sorted(flat),
            "reason": "single_position" if not pairs else ("zero_variance" if flat else None),
        },
        "daily_loss": tail_metrics(daily),
    }


def _risk_history(db, allocation: Allocation, invalid: list[str]) -> dict:
    if not allocation.weights:
        return {"status": "empty_portfolio", "correlations": None, "daily_loss": None}
    end = allocation.as_of
    symbols = sorted(allocation.weights)
    days = repo.open_days(db, end, "SH", HORIZON + 1)
    if len(days) != HORIZON + 1 or days[-1] != end:
        return {"status": "insufficient_evidence", "reason": "incomplete_trading_calendar"}
    for exchange in {symbol_exchange(s) for s in symbols} - {"SH"}:
        if repo.open_days(db, end, exchange, HORIZON + 1) != days:
            return {"status": "insufficient_evidence", "reason": "unaligned_calendars"}
    active = repo.active_qfq(db)
    release_id, checksum, first, last, quality = active
    result = {
        "status": "insufficient_evidence",
        "qfq_release": release_id,
        "qfq_end": last,
        "first_close": days[0],
        "last_close": end,
    }
    if quality != "trusted" or not first or not last or first > days[0] or last < end:
        return {**result, "reason": "qfq_coverage"}
    root = WarmLayerStore().prices_qfq_glob()
    if ReleaseService.compute_parquet_checksum(root) != checksum:
        raise ValueError("QFQ checksum mismatch before read")
    rows = repo.price_rows(db, root, symbols, days)
    if repo.active_qfq(db) != active or ReleaseService.compute_parquet_checksum(root) != checksum:
        raise ValueError("QFQ release changed during read")
    prices = {s: {} for s in symbols}
    for symbol, day, price in rows:
        if day in prices[symbol]:
            raise ValueError(f"Duplicate price: {symbol} {day}")
        prices[symbol][day] = price
    missing = {s: [d for d in days if not p.get(d) or p[d] <= 0] for s, p in prices.items()}
    result["missing_prices"] = {s: v for s, v in missing.items() if v}
    result["last_quote"] = {s: max(p, default=None) for s, p in prices.items()}
    if invalid or any(missing.values()):
        return {**result, "reason": "security_or_price_gap"}
    returns = {s: compute_returns([p[d] for d in days]) for s, p in prices.items()}
    return {**result, **portfolio_statistics(allocation.weights, returns)}


def exposure(allocation: Allocation, membership: list, benchmark: list) -> dict:
    weights = allocation.weights
    if len(membership) != len(weights) or {row[0] for row in membership} != set(weights):
        raise ValueError("Invalid or overlapping industry intervals")
    industry = defaultdict(Decimal)
    invalid = []
    for symbol, listed, delisted, label, kind in membership:
        if (
            not kind
            or (listed and listed > allocation.as_of)
            or (delisted and delisted <= allocation.as_of)
        ):
            invalid.append(symbol)
        industry[label or "unmapped"] += weights[symbol]
    caps = defaultdict(Decimal)
    universe = defaultdict(int)
    matched = defaultdict(int)
    seen = set()
    covered = 0
    for symbol, label, cap in benchmark:
        if symbol in seen:
            raise ValueError("Duplicate industry or valuation input")
        seen.add(symbol)
        universe[label or "unmapped"] += 1
        if cap is not None and cap > 0:
            matched[label or "unmapped"] += 1
            caps[label or "unmapped"] += cap
            covered += 1
    total = sum(caps.values(), ZERO)
    comparison = {}
    for key in sorted(industry.keys() | universe.keys()):
        proxy = caps[key] / total if total and matched[key] else None
        comparison[key] = {
            "portfolio": industry[key],
            "covered": matched[key],
            "universe": universe[key],
            "float_cap_proxy": proxy,
            "difference": industry[key] - proxy
            if proxy is not None and key != "unmapped" and covered == len(seen)
            else None,
        }
    ordered = sorted(weights.values(), reverse=True)
    return {
        "invalid_or_delisted": invalid,
        "max_weight": max(ordered, default=ZERO),
        "top5": sum(ordered[:5], ZERO),
        "hhi": sum((w * w for w in ordered), ZERO),
        "sw_level1_free_float": "insufficient_evidence",
        "industry_source": "sw_industry_history_interval_labels",
        "proxy_universe": len(seen),
        "proxy_covered": covered,
        "industry": comparison,
    }


def exposure_warnings(detail: dict, limit: Decimal | None) -> dict:
    if limit is None:
        return {"status": "not_configured"}
    if not limit.is_finite() or not 0 <= limit <= 1:
        raise ValueError("Industry limit must be between 0 and 1")
    groups = detail["industry"]
    incomplete = groups.get("unmapped", {}).get("portfolio", ZERO) > 0
    return {
        "status": "partial" if incomplete else "research_only",
        "max_industry_weight": limit,
        "excess": {
            label: values["portfolio"] - limit
            for label, values in groups.items()
            if label != "unmapped" and values["portfolio"] > limit
        },
    }


def portfolio_report(
    allocation: Allocation, release: str | None = None, limit: Decimal | None = None
) -> dict:
    with warm_market(release) as (tag, db):
        day = allocation.as_of
        members = repo.membership(db, sorted(allocation.weights), day) if allocation.weights else []
        benchmark = repo.industry_benchmark(db, tag, day)
        detail = exposure(allocation, members, benchmark)
        risk = _risk_history(db, allocation, detail["invalid_or_delisted"])
    return {
        "method": "portfolio_monitor_v1",
        "research_only": True,
        "pit_verified": False,
        "warm_release": tag,
        "allocation": allocation.source,
        "source_id": allocation.source_id,
        "as_of": day,
        "weights": allocation.weights,
        "cash": allocation.cash,
        "exposures": detail,
        "warnings": exposure_warnings(detail, limit),
        "risk": risk,
    }


def stored_allocation(source: str, key: int) -> Allocation:
    with duckdb.connect(settings.metadata_db_path, read_only=True) as db:
        return load_allocation(db, source, key)
