"""List observed stock input gaps in a pinned warm release without opening the control DB."""

import argparse
import json
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import DecimalException
from typing import NamedTuple

import duckdb

from app.utils.trading_session import session_settle_at
from scripts.research import (
    stock_candle_snapshot as candles,
    stock_path_snapshot as market,
    stock_reference_price as reference,
)
from scripts.research.stock_activity import _prints
from scripts.research.stock_candles import Candle, _invalid
from scripts.research.stock_path_indicators import Observation

VERSION = "stock_publication_gaps_v1"
MAX_DAYS = 200


class DateRange(NamedTuple):
    """Calendar dates for SQL bounds only. This is not an exchange calendar."""

    symbols: list[str]
    days: list[date]


def _anchor(day, quotes, ids):
    if day.weekday() >= 5:
        return "weekend_bar"
    problem = candles.quote_issue(quotes, ids)
    if problem:
        return problem
    quote, = quotes
    bar = quote.bar
    problem = market.published_bar_issue(bar)
    if problem:
        return problem
    row = Observation(day, bar.close, bar.volume, bar.amount)
    c = Candle(row, quote.open, quote.high, quote.low)
    if _prints(c) is None:
        return _invalid(c) or "infeasible_trades"
    return None


def _inspect(symbol, observed, bars, shares, problems_by_key, issue, instant, scope):
    days = {day for name, day in bars if name == symbol}
    extra = sorted(day for name, day in shares if name == symbol and day not in days)
    excluded, native, valuation = defaultdict(list), defaultdict(list), defaultdict(list)
    evidence, anchors, late, missing_ids = [], [], [], []
    for day in sorted(days | set(extra)):
        key = symbol, day
        layer, quotes = bars.get(key, (None, []))
        version, matches = shares.get(key, (None, []))
        evidence.append((day, layer, quotes, version, matches))
        if not quotes:
            continue
        if any(q.bar.raw_id is None for q in quotes):
            missing_ids.append(day)
        problem = problems_by_key[key]
        if problem:
            excluded[problem].append(day)
            continue
        anchors.append(day)
        bar = quotes[0].bar
        try:
            reference._turnover(bar.turnover_pct)
        except market.InputIssue as exc:
            native[str(exc)].append(day)
        if issue:
            continue
        try:
            _, stamp = reference._proxy(day, bar.close, int(bar.volume), matches, instant)
        except market.InputIssue as exc:
            valuation[str(exc)].append(day)
        else:
            if stamp > session_settle_at(day):
                late.append(day)
    absent = sorted(observed - days)
    problems = excluded or native or valuation or issue or extra or absent or missing_ids
    result = dict(
        symbol=symbol, status="blocked" if not anchors else "partial" if problems else "ok",
        published_bar_count=len(days), checked_dates=anchors, excluded_bars=dict(excluded),
        missing_raw_id_dates=missing_ids, absent_on_peer_dates=absent,
        valuation_without_bar_dates=extra if not issue else None,
        native_gaps=dict(native), valuation_gaps=None if issue else dict(valuation),
        observed_after_own_settlement_dates=None if issue else late,
    )
    result["inputs_sha256"] = market._digest([scope, evidence, result])
    return result


def _scope():
    return dict(
        version=VERSION, research_only=True, diagnostic_only=True, execution_eligible=False,
        pit_verified=False, calendar_verified=False, security_lifetime_verified=False,
        corporate_actions_verified=False, tradability_verified=False,
        basis="published_unadjusted_stock_bar_dates_only", control_database_opened=False,
        collection_executed=False, factor_values_computed=False,
    )


def read(start: date, as_of: date, symbols: list[str], release: str) -> dict:
    instant = datetime.now(UTC)
    if (type(start) is not date or type(as_of) is not date
            or not 0 <= (as_of - start).days < MAX_DAYS):
        raise market.InputIssue("invalid_or_oversized_date_range")
    if instant < session_settle_at(as_of):
        raise market.InputIssue("end_not_settled")
    if not isinstance(release, str) or not release.strip():
        raise market.InputIssue("explicit_release_required")
    names = market._names(symbols)
    dates = [start + timedelta(days=i) for i in range((as_of - start).days+1)]
    ref = DateRange(names, dates)
    store = candles.WarmLayerStore()
    try:
        tag = candles.checked_release(store, release, "market", "daily_bar")
        layers = candles.daily_bar_layers(store, tag)
    except (KeyError, TypeError, ValueError, AttributeError, OSError) as exc:
        raise market.InputIssue("invalid_daily_bar_inventory") from exc
    with duckdb.connect(":memory:", config=candles.LIMITS) as db:
        bars = candles._prices(db, ref, layers, include_turnover=True)
        shares, issue, valuation_layers = reference._load_shares(db, ref, tag)
    ids = candles.winning_ids(bars)
    problems = {key: _anchor(key[1], quotes, ids) for key, (_, quotes) in bars.items()}
    observed = {day for (_, day), reason in problems.items() if not reason}
    scope = dict(
        **_scope(), release=tag, start=start, as_of=as_of, symbols=names,
        layers=[p.parents[1].name for p in layers], valuation_layers=valuation_layers,
        valuation_issue=issue,
    )
    results = [
        _inspect(s, observed, bars, shares, problems, issue, instant, scope) for s in names
    ]
    states = {r["status"] for r in results}
    return dict(
        **scope, status=states.pop() if len(states) == 1 else "partial", results=results,
        reason=None if any(r["checked_dates"] for r in results) else "no_checkable_bar",
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-date", type=date.fromisoformat, required=True)
    parser.add_argument("--as-of", type=date.fromisoformat, required=True)
    parser.add_argument("--symbol", action="append", required=True)
    parser.add_argument("--release-tag", required=True)
    args = parser.parse_args(argv)
    try:
        report = read(args.start_date, args.as_of, args.symbol, args.release_tag)
    except (duckdb.Error, OSError, ValueError, DecimalException, OverflowError) as exc:
        report = dict(
            **_scope(), status="blocked", results=[], start=args.start_date, as_of=args.as_of,
            reason=str(exc) if isinstance(exc, market.InputIssue) else type(exc).__name__,
        )
    print(json.dumps(report, default=str, sort_keys=True, allow_nan=False))
    return int(report["status"] == "blocked")


if __name__ == "__main__":
    raise SystemExit(main())
