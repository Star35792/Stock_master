"""Research-only industry crowding and index style comparisons."""

from collections import defaultdict
from datetime import date
from decimal import Decimal

from app.factors.rank_ic import mean
from app.repositories.industry_monitoring import IndustryDay, industry_days, style_closes
from app.repositories.portfolio_monitoring import open_days
from app.repositories.research_monitoring import RETURN_SCALE, warm_market

WINDOW = 250
STYLE_PAIRS = {
    "super_large_minus_small": ("000043.SH", "000045.SH"),
    "value_minus_growth": ("000058.SH", "000057.SH"),
}


def styles(rows: list, start: date, end: date) -> dict:
    closes = {(symbol, day): price for symbol, day, price in rows}
    if len(closes) != len(rows):
        raise ValueError("Duplicate index close")
    result = {}
    for key, pair in STYLE_PAIRS.items():
        returns = {
            s: closes[s, end] / closes[s, start] - 1
            if (s, start) in closes and (s, end) in closes
            else None
            for s in pair
        }
        a, b = returns.values()
        result[key] = {
            "start": start,
            "end": end,
            "index_returns": returns,
            "spread": a - b if a is not None and b is not None else None,
            "status": "ok" if None not in (a, b) else "insufficient_evidence",
        }
    return result


def _metrics(row: IndustryDay, market_amount: Decimal | None) -> dict:
    return {
        "amount_share": row.amount / market_amount
        if market_amount and row.amount is not None
        else None,
        "turnover_proxy": row.volume_covered / row.shares if row.shares else None,
        "diffusion20": Decimal(row.positive20) / row.samples20 if row.samples20 else None,
        "momentum60": (
            Decimal(row.return_sum60) / (row.samples60 * RETURN_SCALE) if row.samples60 else None
        ),
    }


def _percentile(values: list) -> Decimal | None:
    if len(values) != WINDOW or None in values or min(values) == max(values):
        return None
    return Decimal(sum(x <= values[-1] for x in values)) / WINDOW


def crowding(days: list[date], observations: list[IndustryDay], threshold: Decimal) -> dict:
    by_date = defaultdict(dict)
    totals = {}
    for row in observations:
        if row.industry in by_date[row.trade_date]:
            raise ValueError("Duplicate industry-day")
        by_date[row.trade_date][row.industry] = row
    for day, group in by_date.items():
        amounts = [r.amount for r in group.values()]
        totals[day] = sum(amounts) if None not in amounts else None
    current = by_date[days[-1]]
    result = []
    for label, row in current.items():
        if not label:
            continue
        coverage = [
            Decimal(by_date[d][label].matched) / by_date[d][label].stocks
            if label in by_date[d]
            else Decimal(0)
            for d in days[-WINDOW:]
        ]
        history = [
            _metrics(by_date[d][label], totals[d]) if label in by_date[d] else {}
            for d in days[-WINDOW:]
        ]
        ranks = {
            k: _percentile([m.get(k) for m in history])
            for k in ("amount_share", "turnover_proxy", "diffusion20")
        }
        score = mean(list(ranks.values())) if None not in ranks.values() else None
        result.append(
            {
                "industry": label,
                "stocks": row.stocks,
                "matched_shares": row.matched,
                "min_matched_fraction": min(coverage),
                "incomplete_turnover_days": WINDOW - coverage.count(1),
                "native_turnover_count": row.native_turnover,
                "samples20": row.samples20,
                "samples60": row.samples60,
                "metrics": history[-1],
                "percentiles": ranks,
                "score": score,
                "flagged": score >= threshold if score is not None else None,
                "status": "ok" if score is not None else "insufficient_evidence",
            }
        )
    result.sort(key=lambda r: (r["score"] is None, -(r["score"] or 0), r["industry"]))
    return {
        "unmapped": current[None].stocks if None in current else 0,
        "stocks": sum(r.stocks for r in current.values()),
        "ranked": sum(r["score"] is not None for r in result),
        "industries": result,
    }


def industry_report(as_of: date, threshold: Decimal, release: str | None = None) -> dict:
    if not threshold.is_finite() or not 0 <= threshold <= 1:
        raise ValueError("Threshold must be between 0 and 1")
    with warm_market(release) as (tag, db):
        days = open_days(db, as_of, "SH", WINDOW + 60)
        if not days or days[-1] != as_of:
            raise ValueError("Expected an open session as of date")
        rows = industry_days(db, tag, days[0], as_of)
        summary = crowding(days, rows, threshold)
        style = {"status": "insufficient_evidence"}
        if len(days) >= 21:
            endpoints = [days[-21], as_of]
            quotes = style_closes(db, [s for pair in STYLE_PAIRS.values() for s in pair], endpoints)
            style = styles(quotes, *endpoints)
    return {
        "method": "industry_monitor_v1",
        "as_of": as_of,
        "warm_release": tag,
        "research_only": True,
        "pit_verified": False,
        "window": WINDOW,
        "threshold": threshold,
        "industry_source": "sw_industry_history_interval_labels",
        "turnover_source": "matched_volume_over_valuation_history_free_shares_a_proxy",
        "turnover_unit": "ratio",
        "native_crowding": "insufficient_evidence",
        "styles": style,
        "status": "ok" if summary["ranked"] else "insufficient_evidence",
        **summary,
    }
