"""Reconcile 10, 15 or 20 daily anchors with archived five-minute evidence. No factors."""

import argparse
import json
from collections import Counter
from datetime import date, datetime
from decimal import DecimalException

import duckdb

from app.config.settings import settings
from app.repositories.research_monitoring import checked_release
from app.repositories.warm_layer import WarmLayerStore
from app.utils.trading_session import SHANGHAI, session_settle_at
from scripts.ingest import baostock_minute_inventory as archive
from scripts.research import stock_candle_snapshot as prices, stock_path_snapshot as market
from scripts.research.daily_bar_inventory import daily_bar_layers
from scripts.research.intraday_volume_impact import (
    BARS_PER_SESSION,
    CORRELATION_SESSIONS,
    NOISE_SESSIONS,
    SESSION_COUNT,
    interval_ends,
)
from scripts.research.stock_candles import _invalid

WINDOWS = (SESSION_COUNT, NOISE_SESSIONS, CORRELATION_SESSIONS)
SCOPE = dict(
    version="five_minute_coverage_v1", research_only=True, pit_verified=False,
    execution_eligible=False, minute_data_published=False, evidence_only=True,
    required_sessions=SESSION_COUNT, intervals_per_day=BARS_PER_SESSION,
    collection_entry="scripts.ingest.collect_baostock_execution_evidence",
    frequency="5",
)


def _scope(sessions: int) -> dict:
    if type(sessions) is not int or sessions not in WINDOWS:
        raise market.InputIssue("expected_ten_fifteen_or_twenty_sessions")
    return dict(SCOPE, required_sessions=sessions)


def _calendar(db, ref):
    prices.check_full_days(db, ref)
    return {d: interval_ends(d) for d in ref.days}


def _stock(ref, bars, ids, receipts, symbol, release, scope):
    life = ref.lifetimes.get(symbol)
    missing, matches, reconcile, daily_gaps, actions_in_window = [], [], [], [], []
    sessions, inputs, sources = [], [], set()
    for day in ref.days:
        key = symbol, day
        record, totals = receipts[key]
        layer, quotes = bars.get(key, (None, []))
        actions, statuses = ref.actions.get(key, ()), ref.statuses.get(key, ())
        candle = prices._row(day, life, quotes, actions, statuses, ids)
        gap = _invalid(candle)
        if actions and day != ref.days[0]:
            actions_in_window.append(day)
        entry = dict(
            trade_date=day, receipt=record, daily_issue=gap, layer=layer, mismatches=None,
        )
        if gap:
            daily_gaps.append(day)
        else:
            sources.add(quotes[0].bar.source)
        if record["status"] == "missing_archive":
            missing.append(day)
        elif record["status"] != "checked":
            reconcile.append(day)
        elif not gap:
            anchor = archive.DailyTotals(
                candle.open, candle.high, candle.low,
                candle.row.close, candle.row.volume, candle.row.amount,
            )
            entry["mismatches"] = [
                name for name in anchor._fields if getattr(anchor, name) != getattr(totals, name)
            ]
            if entry["mismatches"]:
                reconcile.append(day)
            else:
                matches.append(day)
        sessions.append(entry)
        inputs.append((day, layer, quotes, statuses, actions, entry))
    # A missing record is distinct from a failed request, a suspended day or a mismatch.
    state = "reconcile" if reconcile or daily_gaps or actions_in_window or len(sources) > 1 else (
        "incomplete" if missing or len(ref.days) != scope["required_sessions"] else "matched"
    )
    return dict(
        symbol=symbol, status=state, missing_archive=missing, reconcile_dates=reconcile,
        daily_sources=sorted(sources), mixed_daily_sources=len(sources) > 1,
        daily_gap_dates=daily_gaps, scale_break_dates=actions_in_window,
        matched_dates=matches, sessions=sessions,
        inputs_sha256=market._digest([scope, release, symbol, life, inputs]),
    )


def review(db, ref, layers, receipts, release, *, sessions: int = SESSION_COUNT):
    scope = _scope(sessions)
    if not 1 <= len(ref.days) <= sessions:
        raise market.InputIssue("invalid_calendar_length")
    bars = prices._prices(db, ref, layers)
    ids = Counter(
        quote.bar.raw_id for _, quotes in bars.values() for quote in quotes
        if type(quote.bar.raw_id) is int and quote.bar.raw_id > 0
    )
    results = [_stock(ref, bars, ids, receipts, name, release, scope) for name in ref.symbols]
    states = {r["status"] for r in results}
    return dict(
        **scope, as_of=ref.days[-1], release=release, start=ref.days[0],
        status=states.pop() if len(states) == 1 else "partial", results=results,
        calendar_sha256=market._digest(ref.days), calendar_shortfall=sessions-len(ref.days),
    )


def read(
    as_of: date, symbols: list[str], release: str | None = None, *, sessions: int = SESSION_COUNT,
):
    _scope(sessions)
    if type(as_of) is not date or datetime.now(SHANGHAI) < session_settle_at(as_of):
        raise market.InputIssue("session_not_settled")
    names = market._names(symbols)
    if len(names) > 8 or any(s[-2:] not in ("SH", "SZ") for s in names):
        raise market.InputIssue("expected_one_to_eight_sh_sz_stocks")
    if release is not None and not release.strip():
        raise market.InputIssue("empty_release_tag")
    store = WarmLayerStore()
    try:
        tag = checked_release(store, release, "market", "daily_bar")
        layers = daily_bar_layers(store, tag)
    except (KeyError, TypeError, ValueError, AttributeError, OSError) as exc:
        raise market.InputIssue("invalid_daily_bar_inventory") from exc
    with duckdb.connect(
        str(settings.metadata_db_path), read_only=True, config=prices.LIMITS,
    ) as control:
        control.execute("BEGIN TRANSACTION")
        ref = market.reference(control, as_of, names, history=sessions)
        calendar = _calendar(control, ref)
        try:
            receipts = archive.inspect(control, names, calendar)
        except (TypeError, ValueError, KeyError, AttributeError, RecursionError) as exc:
            raise market.InputIssue("minute_inventory_unavailable") from exc
        control.execute("COMMIT")
    with duckdb.connect(":memory:", config=prices.LIMITS) as db:
        return review(db, ref, layers, receipts, tag, sessions=sessions)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", required=True, type=date.fromisoformat)
    parser.add_argument("--symbol", required=True, action="append")
    parser.add_argument("--release-tag")
    parser.add_argument("--sessions", type=int, choices=WINDOWS, default=SESSION_COUNT)
    args = parser.parse_args(argv)
    try:
        report = read(args.as_of, args.symbol, args.release_tag, sessions=args.sessions)
    except (duckdb.Error, OSError, ValueError, DecimalException) as exc:
        report = dict(
            **_scope(args.sessions), as_of=args.as_of, status="blocked", results=[],
            reason=str(exc) if isinstance(exc, market.InputIssue) else type(exc).__name__,
        )
    print(json.dumps(report, sort_keys=True, default=str, allow_nan=False))
    return int(report["status"] == "blocked")


if __name__ == "__main__":
    raise SystemExit(main())
