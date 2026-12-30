"""Ex-post high-on-low index regression for one settled session.

The 18-session regression includes the requested date. Its comparison sample
contains exactly 600 consecutive earlier slopes, never today's observation.
Choose a pinned warm release (default) or the main market table alone.
No adjusted prices, total-return proxies, holdings, or trading thresholds.
"""

import argparse
import json
from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import Context, Decimal, DecimalException, localcontext
from fractions import Fraction
from hashlib import sha256
from itertools import groupby
from operator import itemgetter
from typing import NamedTuple

import duckdb

from app.config.settings import settings
from app.repositories.portfolio_monitoring import open_days
from app.repositories.research_monitoring import checked_release
from app.repositories.warm_layer import WarmLayerStore
from app.utils.trading_session import SHANGHAI, session_settle_at
from scripts.research.daily_bar_inventory import daily_bar_layers

VERSION = "index_range_strength_v1"
WINDOW, PRIOR = 18, 600
HISTORY = WINDOW + PRIOR
POINT_SCALE = 10_000
CSI = {"000300.SH", "000905.SH", "000852.SH"}
INDICES = CSI | {
    "000001.SH", "000010.SH", "000016.SH", "000688.SH",
    "399001.SZ", "399006.SZ", "399106.SZ",
}
LIMITS = {"threads": 1, "memory_limit": "256MB", "max_temp_directory_size": "0B"}


class InputIssue(ValueError):
    """Report a bounded reason without exposing a database path."""


def _digest(data) -> str:
    payload = json.dumps(data, default=str, sort_keys=True, separators=(",", ":"))
    return sha256(payload.encode()).hexdigest()


def _names(symbols):
    names = sorted(s.upper().strip() for s in symbols)
    if not names or len(set(names)) != len(names) or not set(names) <= INDICES:
        raise InputIssue("expected_distinct_broad_price_indices")
    return names


class Reference(NamedTuple):
    days: list[date]
    calendar_issues: list[date]
    security: list[tuple]
    statuses: dict
    calendar_digest: str | None = None


def _reference(db, names, end, *, history: int = HISTORY, check_calendar=None):
    if type(history) is not int or not 1 <= history <= HISTORY:
        raise InputIssue("invalid_history")
    exchanges = {s[-2:] for s in names}
    if CSI.intersection(names):
        exchanges.update(("SH", "SZ"))
    calendars = {e: Counter(open_days(db, end, e, history)) for e in exchanges}
    registry, events = defaultdict(list), defaultdict(list)
    for symbol, *identity in db.execute("""
        SELECT symbol, security_type, exchange, currency, list_date, delist_date
        FROM market.security WHERE symbol IN (SELECT unnest(?)) ORDER BY ALL
    """, [names]).fetchall():
        registry[symbol].append(tuple(identity))
    sessions = sorted(set().union(*calendars.values()))
    if not sessions or sessions[-1] != end:
        raise InputIssue("not_an_open_session")
    for symbol, day, *event in db.execute("""
        WITH grid AS (SELECT unnest(?) AS day)
        SELECT symbol, day, status, source_name, trade_date, effective_from, effective_to
        FROM market.security_status_event JOIN grid
          ON trade_date <= day AND (trade_date=day OR day BETWEEN effective_from AND effective_to)
        WHERE symbol IN (SELECT unnest(?)) AND trade_date<=? AND (trade_date>=? OR effective_to>=?)
        ORDER BY ALL
    """, [sessions, names, end, sessions[0], sessions[0]]).fetchall():
        events[symbol, day].append(event)
    refs, checks = {}, {}
    for symbol in names:
        venues = ("SH", "SZ") if symbol in CSI else (symbol[-2:],)
        days = sorted(set().union(*(calendars[e] for e in venues)))[-history:]
        if not days or days[-1] != end:
            refs[symbol] = Reference([], [end], registry[symbol], {})
            continue
        issues = {d for d in days if any(calendars[e][d] != 1 for e in venues)}
        digest = None
        if check_calendar is not None:
            if venues not in checks:
                checks[venues] = check_calendar(db, venues, days)
            conflicts, digest = checks[venues]
            issues.update(conflicts)
        statuses = {d: events[symbol, d] for d in days if (symbol, d) in events}
        refs[symbol] = Reference(days, sorted(issues), registry[symbol], statuses, digest)
    return refs


class Bar(NamedTuple):
    kind: str
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    quality: str
    suspect: bool
    suspended: bool
    source: str
    raw_id: int


def _prices(db, folders, refs):
    """Read one main table (folders=None) or newest-first warm tables.

    The generic warm view uses row_number, which can hide same-layer duplicates.
    Select the winning layer before judging type or quality. A bad correction
    must never resurrect a superseded parent observation.
    """
    result = {s: {} for s in refs}
    active = [s for s, ref in refs.items() if ref.days]
    if not active:
        raise InputIssue("not_an_open_session")
    start = min(refs[s].days[0] for s in active)
    end = max(refs[s].days[-1] for s in active)
    keys = ",".join("?" for _ in active)
    for folder in [None] if folders is None else folders:
        if folder is None:
            table, params, layer = "market.daily_bar", [], None
        else:
            from app.database.lake_binding import layer_scan

            table = layer_scan(folder, union_by_name=True)
            params, layer = [], folder.parent.parent.name
        rows = db.execute(f"""
            SELECT symbol, trade_date, security_type, open, high, low, close,
                   quality_status, is_suspect, is_suspended, source_name, selected_raw_id
            FROM {table}
            WHERE symbol IN ({keys}) AND adjust_type='none' AND trade_date BETWEEN ? AND ?
            ORDER BY ALL
        """, [*params, *active, start, end]).fetchall()
        for (symbol, day), group in groupby(rows, key=itemgetter(0, 1)):
            if day < refs[symbol].days[0] or day in result[symbol]:
                continue
            result[symbol][day] = (layer, [Bar(*r[2:]) for r in group])
    return result


def _ticks(value):
    if (type(value) is not Decimal or not value.is_finite() or not 0 < value < 10**14
            or value.as_tuple().exponent < -4):
        raise InputIssue("invalid_price")
    return int(Fraction(value) * POINT_SCALE)


class OHLC(NamedTuple):
    """Complete unadjusted bar in integer 1/10000 index points."""

    open: int
    high: int
    low: int
    close: int


def _point(rows, events, ids) -> OHLC:
    if any(e[0] == "suspended" for e in events):
        raise InputIssue("suspended")
    if any(e[0] != "normal" or not isinstance(e[1], str) or not e[1].strip() for e in events):
        raise InputIssue("status_conflict")
    if not rows:
        raise InputIssue("missing_bar")
    if len(rows) != 1:
        raise InputIssue("duplicate_bar")
    bar = rows[0]
    if bar.kind != "index" or bar.quality != "trusted" or bar.suspect is not False:
        raise InputIssue("untrusted_index_bar")
    if bar.suspended is not False:
        raise InputIssue("suspended" if bar.suspended else "unknown_trade_status")
    if (not isinstance(bar.source, str) or not bar.source.strip() or type(bar.raw_id) is not int
            or bar.raw_id <= 0 or ids[bar.raw_id] != 1):
        raise InputIssue("untraceable_bar")
    opening, high, low, close = map(_ticks, (bar.open, bar.high, bar.low, bar.close))
    if not low <= opening <= high or not low <= close <= high:
        raise InputIssue("inconsistent_ohlc")
    return OHLC(opening, high, low, close)


def _fit(points) -> tuple[Fraction, Fraction]:
    """OLS with intercept. All prices are in integer 1/10000 index points."""
    if len(points) != WINDOW:
        raise InputIssue("incomplete_window")
    x, y = zip(*points, strict=True)
    sx, sy = sum(x), sum(y)
    xx = WINDOW * sum(v*v for v in x) - sx*sx
    yy = WINDOW * sum(v*v for v in y) - sy*sy
    if not xx or not yy:
        raise InputIssue("constant_low" if not xx else "constant_high")
    xy = WINDOW * sum(a*b for a, b in points) - sx*sy
    return Fraction(xy, xx), Fraction(xy*xy, xx*yy)


def _decimal(value):
    return Decimal(value.numerator) / Decimal(value.denominator)


def _statistics(current, prior):
    """Keep the moments rational through the sample-variance calculation."""
    result = dict(slope=None, r_squared=None, z=None, z_times_r_squared=None)
    if current is None:
        return result, "incomplete_or_degenerate_current_window"
    slope, r2 = current
    with localcontext(Context(prec=80)):
        result.update(slope=format(_decimal(slope), ".24g"), r_squared=format(_decimal(r2), ".24g"))
        if len(prior) != PRIOR:
            return result, "insufficient_consecutive_prior_slopes"
        mean = sum(prior, Fraction()) / PRIOR
        variance = (sum(s*s for s in prior) - PRIOR * mean**2) / (PRIOR - 1)
        if not variance:
            return result, "constant_prior_slopes"
        z = _decimal(slope - mean) / _decimal(variance).sqrt()
        result.update(z=format(z, ".24g"), z_times_r_squared=format(z*_decimal(r2), ".24g"))
        return result, None


def _scope(main_market, release, *, version=VERSION):
    return dict(
        version=version, origin="main_market" if main_market else "warm_release",
        table="market.daily_bar", release=release, research_only=True, diagnostic_only=True,
        pit_verified=False, execution_eligible=False,
    )


def _results(refs, prices, scope, *, history=HISTORY, describe=None):
    # selected_raw_id identifies one raw row across all symbols. Count only
    # winning layers, without querying or hashing any underlying raw payload.
    ids = Counter(
        bar.raw_id for observations in prices.values() for _, rows in observations.values()
        for bar in rows if type(bar.raw_id) is int and bar.raw_id > 0
    )
    return [
        _result(s, refs[s], prices[s], scope, ids, history, describe or _strength) for s in refs
    ]


def _result(symbol, ref, prices, scope, ids, history, describe):
    days = ref.days
    reused = sorted({
        (bar.raw_id, ids[bar.raw_id]) for _, rows in prices.values() for bar in rows
        if type(bar.raw_id) is int and ids[bar.raw_id] > 1
    })
    conflict_digest = _digest(reused) if reused else None
    evidence = _digest([
        scope, symbol, ref.calendar_digest or days, ref.calendar_issues, ref.security,
        sorted(ref.statuses.items()), sorted(prices.items()), conflict_digest,
    ])
    base = dict(
        symbol=symbol, inputs_sha256=evidence, calendar_sha256=ref.calendar_digest or _digest(days),
        reused_raw_id_count=len(reused), reused_raw_ids_sha256=conflict_digest,
        start=days[0] if days else None,
        calendar_sessions_missing=history-len(days),
    )
    if not days:
        return dict(**base, status="blocked", reason="not_an_open_session")
    if len(ref.security) != 1 or ref.security[0][:3] != ("index", symbol[-2:], "CNY"):
        return dict(**base, status="blocked", reason="unconfirmed_index_identity")
    listed, delisted = ref.security[0][3:]
    gaps, sources, layers = defaultdict(list), Counter(), Counter()
    points = []
    sessions = set(days)
    for day in sorted(sessions | prices.keys()):
        layer, rows = prices.get(day, (None, []))
        try:
            if day not in sessions:
                raise InputIssue("off_calendar_bar")
            if day in ref.calendar_issues:
                raise InputIssue("calendar_conflict")
            if (listed and day < listed) or (delisted and day >= delisted):
                raise InputIssue("outside_index_lifetime")
            point = _point(rows, ref.statuses.get(day, []), ids)
        except InputIssue as exc:
            gaps[str(exc)].append(day)
            points.append((day, None))
            continue
        sources[rows[0].source] += 1
        if layer is not None:
            layers[layer] += 1
        points.append((day, point))
    metrics = describe(days, points, gaps)
    return dict(
        **base, **metrics, gaps=dict(gaps), accepted_sources=dict(sources),
        accepted_layers=dict(layers),
    )


def _strength(days, points, gaps):
    run, slopes, current = [], [], None
    for day, point in points:
        if point is None:
            run.clear()
            if day != days[-1]:
                slopes.clear()
            continue
        run.append((point.low, point.high))
        if len(run) < WINDOW:
            continue
        try:
            fit = _fit(run[-WINDOW:])
        except InputIssue as exc:
            gaps[str(exc)].append(day)
            if day != days[-1]:
                slopes.clear()
            continue
        if day == days[-1]:
            current = fit
        else:
            slopes.append(fit[0])
    stats, reason = _statistics(current, slopes)
    return dict(
        **stats, status="ok" if not reason else "partial" if current else "blocked",
        z_blocker=reason, consecutive_prices=len(run),
        consecutive_prior_slopes=len(slopes), prior_slope_shortfall=PRIOR-len(slopes),
        current_window_start=days[-WINDOW] if len(days) >= WINDOW else None,
        current_window_price_shortfall=max(0, WINDOW-len(run)),
        prior_sample_through=days[-2] if len(slopes) else None,
        additional_sessions_for_price_coverage=HISTORY-len(run),
    )


def _read(as_of, symbols, release, *, main_market, history, version, describe, check_calendar=None):
    """Read one settled, bounded price origin and apply a per-index description."""
    names = _names(symbols)
    if type(as_of) is not date or datetime.now(SHANGHAI) < session_settle_at(as_of):
        raise InputIssue("session_not_settled")
    if type(main_market) is not bool or (main_market and release is not None):
        raise InputIssue("choose_one_price_origin")
    if release is not None and not release.strip():
        raise InputIssue("empty_release_tag")
    folders, tag = [], None
    if not main_market:
        store = WarmLayerStore()
        try:
            tag = checked_release(store, release, "market", "daily_bar")
            folders = daily_bar_layers(store, tag)
        except (KeyError, TypeError, ValueError, AttributeError, OSError) as exc:
            raise InputIssue("invalid_daily_bar_inventory") from exc
    with duckdb.connect(str(settings.metadata_db_path), read_only=True, config=LIMITS) as control:
        control.execute("BEGIN TRANSACTION")
        refs = _reference(control, names, as_of, history=history, check_calendar=check_calendar)
        if main_market:
            prices = _prices(control, None, refs)
        control.execute("COMMIT")
    if not main_market:
        with duckdb.connect(":memory:", config=LIMITS) as warm:
            prices = _prices(warm, folders, refs)
    scope = _scope(main_market, tag, version=version)
    results = _results(refs, prices, scope, history=history, describe=describe)
    states = {row["status"] for row in results}
    return dict(
        **scope, status=states.pop() if len(states) == 1 else "partial", as_of=as_of,
        layers=[f.parent.parent.name for f in folders],
        security_type="index", adjust_type="none", required_sessions=history, results=results,
    )


def read(
    as_of: date, symbols: list[str], release: str | None = None, *, main_market: bool = False,
) -> dict:
    report = _read(
        as_of, symbols, release, main_market=main_market, history=HISTORY,
        version=VERSION, describe=_strength,
    )
    return dict(
        **report, window=WINDOW, prior_slopes_required=PRIOR, prior_excludes_current=True,
        sample_ddof=1,
    )


def _cli(argv, *, description, reader, version) -> int:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--as-of", required=True, type=date.fromisoformat)
    parser.add_argument("--symbol", action="append", type=str.upper, choices=sorted(INDICES))
    origin = parser.add_mutually_exclusive_group()
    origin.add_argument("--release-tag")
    origin.add_argument(
        "--main-market", action="store_true",
        help="Use only the main market table in the read-only reference transaction.",
    )
    args = parser.parse_args(argv)
    try:
        report = reader(args.as_of, args.symbol or ["000300.SH"], args.release_tag,
                        main_market=args.main_market)
    except (duckdb.Error, OSError, ValueError, DecimalException) as exc:
        report = dict(
            **_scope(args.main_market, None, version=version),
            status="blocked", as_of=args.as_of, results=[],
            reason=str(exc) if isinstance(exc, InputIssue) else type(exc).__name__,
        )
    print(json.dumps(report, default=str, sort_keys=True, allow_nan=False))
    return int(report["status"] == "blocked")


def main(argv=None) -> int:
    return _cli(argv, description=__doc__, reader=read, version=VERSION)


if __name__ == "__main__":
    raise SystemExit(main())
