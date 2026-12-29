"""Read one settled stock candle and at most 24 preceding exchange sessions."""

import argparse
import json
from collections import Counter
from datetime import date, datetime
from decimal import Decimal, DecimalException
from itertools import groupby
from operator import itemgetter
from typing import NamedTuple

import duckdb

from app.config.settings import settings
from app.repositories.research_monitoring import checked_release
from app.repositories.warm_layer import WarmLayerStore
from app.utils.trading_session import SHANGHAI, session_settle_at
from scripts.research import stock_path_snapshot as market
from scripts.research.daily_bar_inventory import daily_bar_layers
from scripts.research.stock_candles import HISTORY, PREVIOUS, WINDOW, Candle, measurements
from scripts.research.stock_path_indicators import Observation

VERSION = "stock_candles_v1"
LIMITS = {"threads": 1, "memory_limit": "256MB", "max_temp_directory_size": "0B"}


class Quote(NamedTuple):
    kind: str
    open: Decimal
    high: Decimal
    low: Decimal
    bar: market.StockBar


def _prices(db, ref, layers, *, include_turnover=False):
    """Choose the newest revision before judging its contents or security type."""
    bars = {}
    keys = ",".join("?" for _ in ref.symbols)
    for layer in layers:
        pattern = layer.as_posix()+"/**/*.parquet"
        turnover = "NULL"
        if include_turnover:
            columns = db.execute("""
                SELECT * FROM read_parquet(?, hive_partitioning=true, union_by_name=true) LIMIT 0
            """, [pattern]).description
            if any(name == "turnover_rate" for name, *_ in columns):
                turnover = "turnover_rate"
        rows = db.execute(f"""
            SELECT symbol, trade_date, security_type, open, high, low, close, volume, amount,
                   {turnover} AS turnover_pct, quality_status, is_suspect, is_suspended,
                   source_name, selected_raw_id,
                   low>0 AND low<=open AND low<=close AND high>=open AND high>=close
            FROM read_parquet(?, hive_partitioning=true, union_by_name=true)
            WHERE symbol IN ({keys}) AND adjust_type='none' AND trade_date BETWEEN ? AND ?
            ORDER BY ALL
        """, [
            pattern, *ref.symbols, ref.days[0], ref.days[-1],
        ]).fetchall()
        for key, group in groupby(rows, key=itemgetter(0, 1)):
            if key in bars:
                continue
            if key[1] not in ref.days:
                raise market.InputIssue("off_calendar_bar")
            quotes = [Quote(*row[2:6], market.StockBar(*row[6:])) for row in group]
            bars[key] = (layer.parents[1].name, quotes)
    return bars


def quote_issue(quotes, ids):
    """Validate the winning quotes and their IDs independently of the trading calendar."""
    if len(quotes) > 1:
        return "duplicate_bar"
    if not quotes:
        return None
    quote, = quotes
    if quote.kind != "stock":
        return "wrong_security_type"
    key = quote.bar.raw_id
    if key is not None and (type(key) is not int or key <= 0 or ids[key] != 1):
        return "invalid_or_reused_raw_id"
    return None


def winning_ids(bars):
    return Counter(
        q.bar.raw_id for _, quotes in bars.values() for q in quotes
        if type(q.bar.raw_id) is int and q.bar.raw_id > 0
    )


def _row(day, life, quotes, actions, statuses, ids):
    problem = quote_issue(quotes, ids)
    if problem:
        return Candle(Observation(day, blocked=problem))
    if not quotes:
        return Candle(market.session(day, life, None, None, actions, statuses))
    quote, = quotes
    obs = market.session(day, life, quote.bar, None, actions, statuses)
    return Candle(obs, quote.open, quote.high, quote.low)


def candle_windows(db, ref, layers, release: str, version: str, *, include_turnover=False):
    """Yield evidence and bars together so all consumers count the same winning raw IDs."""
    bars = _prices(db, ref, layers, include_turnover=include_turnover)
    ids = winning_ids(bars)
    for symbol in ref.symbols:
        life = ref.lifetimes.get(symbol)
        evidence, rows, absent = [], [], []
        for day in ref.days:
            layer, quotes = bars.get((symbol, day), (None, []))
            actions = ref.actions.get((symbol, day), ())
            statuses = ref.statuses.get((symbol, day), ())
            row = _row(day, life, quotes, actions, statuses, ids)
            if any(q.bar.raw_id is None for q in quotes):
                absent.append(day)
            evidence.append((day, layer, quotes, actions, statuses, row.row.blocked))
            rows.append(row)
        yield dict(
            symbol=symbol, missing_raw_id_dates=absent,
            inputs_sha256=market._digest([version, release, symbol, life, evidence]),
        ), rows


def snapshot(db, ref, layers, release: str) -> dict:
    results = [
        dict(**proof, **measurements(rows))
        for proof, rows in candle_windows(db, ref, layers, release, VERSION)
    ]
    states = {r["status"] for r in results}
    return dict(
        version=VERSION, release=release, as_of=ref.days[-1], start=ref.days[0],
        research_only=True, pit_verified=False, execution_eligible=False,
        status=states.pop() if len(states) == 1 else "partial", results=results,
        calendar_sha256=market._digest(ref.days), calendar_shortfall=HISTORY-len(ref.days),
        window=WINDOW, prior_sessions=PREVIOUS, layers=[layer.parents[1].name for layer in layers],
    )


def check_full_days(db, ref) -> None:
    """Check the full-day assumption and any explicit exchange adjacency links."""
    venues = sorted({"SH", *(s[-2:] for s in ref.symbols)})
    records = db.execute("""
        SELECT exchange, trade_date, is_open, is_half_day, previous_trade_date, next_trade_date
        FROM market.trading_calendar
        WHERE exchange IN (SELECT unnest(?)) AND trade_date IN (SELECT unnest(?))
    """, [venues, ref.days]).fetchall()
    dates = {(venue, d) for venue, d, *_ in records}
    if len(dates) != len(records) or len(dates) != len(venues) * len(ref.days):
        raise market.InputIssue("ambiguous_calendar")
    for _, day, is_open, half, prior, following in records:
        i = ref.days.index(day)
        if (day.weekday() >= 5 or is_open is not True or half is not False
                or (prior is not None and (prior >= day or prior.weekday() >= 5
                                            or (i and prior != ref.days[i-1])))
                or (following is not None and (following <= day or following.weekday() >= 5
                    or (i+1 < len(ref.days) and following != ref.days[i+1])))):
            raise market.InputIssue("inconsistent_full_day_calendar")


def read_window(
    as_of: date, symbols: list[str], release: str | None, *, history, build,
    require_full_days: bool = False,
) -> dict:
    """Read settled market inputs only, with the caller's fixed window and summarizer."""
    if type(as_of) is not date or datetime.now(SHANGHAI) < session_settle_at(as_of):
        raise market.InputIssue("session_not_settled")
    names = market._names(symbols)
    if release is not None and not release.strip():
        raise market.InputIssue("empty_release_tag")
    store = WarmLayerStore()
    try:
        tag = checked_release(store, release, "market", "daily_bar")
        layers = daily_bar_layers(store, tag)
    except (KeyError, TypeError, ValueError, AttributeError, OSError) as exc:
        raise market.InputIssue("invalid_daily_bar_inventory") from exc
    with duckdb.connect(str(settings.metadata_db_path), read_only=True, config=LIMITS) as control:
        control.execute("BEGIN TRANSACTION")
        ref = market.reference(control, as_of, names, history=history)
        if require_full_days:
            check_full_days(control, ref)
        control.execute("COMMIT")
    with duckdb.connect(":memory:", config=LIMITS) as db:
        return build(db, ref, layers, tag)


def read(as_of: date, symbols: list[str], release: str | None = None) -> dict:
    return read_window(as_of, symbols, release, history=HISTORY, build=snapshot)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", required=True, type=date.fromisoformat)
    parser.add_argument("--symbol", required=True, action="append")
    parser.add_argument("--release-tag")
    args = parser.parse_args(argv)
    try:
        report = read(args.as_of, args.symbol, args.release_tag)
    except (duckdb.Error, OSError, ValueError, DecimalException) as exc:
        report = dict(
            version=VERSION, as_of=args.as_of, research_only=True, pit_verified=False,
            execution_eligible=False, status="blocked", results=[],
            reason=str(exc) if isinstance(exc, market.InputIssue) else type(exc).__name__,
        )
    print(json.dumps(report, default=str, sort_keys=True, allow_nan=False))
    return int(report["status"] == "blocked")


if __name__ == "__main__":
    raise SystemExit(main())
