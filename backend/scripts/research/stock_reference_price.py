"""A trailing turnover-weighted price reference at a settled close, never a cost basis."""

import argparse
import json
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, DecimalException, localcontext
from fractions import Fraction
from itertools import groupby
from operator import itemgetter
from typing import NamedTuple

import duckdb

from app.repositories.warm_layer import WarmLayerStore
from app.utils.trading_session import session_settle_at
from scripts.research import stock_candle_snapshot as candles, stock_path_snapshot as market
from scripts.research.stock_activity import _prints
from scripts.research.stock_candles import Candle, _invalid
from scripts.research.stock_path_indicators import CONTEXT, adjustment_terms
from scripts.research.stock_session_returns import _value

VERSION = "stock_reference_price_v1"
WINDOW = 100


class ShareRow(NamedTuple):
    close: Decimal
    free: Decimal
    total: Decimal
    float_cap: Decimal
    source: str
    observed: str
    pit: bool


def _shares(db, ref, layers):
    """Resolve the winning valuation layer before testing any field or counting duplicates."""
    keys = ",".join("?" for _ in ref.symbols)
    days = set(ref.days)
    result = {}
    for layer in layers:
        rows = db.execute(f"""
            SELECT symbol, trade_date, close, free_shares_a, total_shares, float_market_cap,
                   source_name, observed_at, pit_verified
            FROM read_parquet(?, hive_partitioning=true, union_by_name=true)
            WHERE symbol IN ({keys}) AND trade_date BETWEEN ? AND ?
            ORDER BY ALL
        """, [layer.as_posix()+"/**/*.parquet", *ref.symbols, ref.days[0], ref.days[-1]]).fetchall()
        for key, group in groupby(rows, key=itemgetter(0, 1)):
            if key in result:
                continue
            if key[1] not in days:
                raise market.InputIssue("off_calendar_valuation")
            result[key] = layer.parents[1].name, [ShareRow(*r[2:]) for r in group]
    return result


def _load_shares(db, ref, release):
    try:
        layers = market._check_valuation_chain(WarmLayerStore(), release)
        if not layers:
            return {}, "valuation_unpublished", []
        observations = _shares(db, ref, layers)
    except (duckdb.Error, OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}, "invalid_valuation_inventory", []
    return observations, None, [p.parents[1].name for p in layers]


def _positive(x):
    return (type(x) is Decimal and x.is_finite() and 0 < x < 10**24
            and x.as_tuple().exponent >= -6)


def _turnover(value):
    if value is None:
        raise market.InputIssue("missing_turnover_pct")
    if (type(value) is not Decimal or not value.is_finite() or not 0 <= value <= 100
            or value.as_tuple().exponent < -6):
        raise market.InputIssue("invalid_turnover_pct")
    return Fraction(value) / 100


def _proxy(day, close, volume, matches, audit_time):
    if not matches:
        raise market.InputIssue("missing_valuation")
    if len(matches) != 1:
        raise market.InputIssue("duplicate_valuation")
    info, = matches
    if info.source != "eastmoney" or info.pit is not False:
        raise market.InputIssue("unexpected_valuation_source_or_scope")
    if not _positive(info.close) or info.close != close:
        raise market.InputIssue("valuation_close_mismatch")
    if (not all(_positive(x) and x == x.to_integral_value() for x in (info.total, info.free))
            or info.free > info.total or volume > info.free):
        raise market.InputIssue("invalid_free_share_count_or_volume")
    if (not _positive(info.float_cap)
            or Fraction(info.free)*Fraction(close) != Fraction(info.float_cap)):
        raise market.InputIssue("float_cap_mismatch")
    if type(info.observed) is not str or len(info.observed) > 48:
        raise market.InputIssue("invalid_observation_time")
    try:
        stamp = datetime.fromisoformat(info.observed)
        if (info.observed != stamp.isoformat() or stamp.utcoffset() != timedelta(0)
                or not session_settle_at(day) <= stamp <= audit_time):
            raise ValueError
    except (ValueError, OverflowError) as exc:
        raise market.InputIssue("invalid_observation_time") from exc
    return Fraction(volume, int(info.free)), stamp


def _reference(prices, rates, close, gaps):
    """Reverse survival product. The newest day's weight uses no later turnover."""
    if len(prices) != WINDOW or len(rates) != WINDOW or gaps:
        return dict(
            status="blocked", gaps=dict(gaps), reference_cny=None, close_relative=None,
            reason="incomplete_window",
        )
    retained, weighted = Fraction(1), Fraction()
    for price, rate in zip(reversed(prices), reversed(rates), strict=True):
        weighted += price * rate * retained
        retained *= 1 - rate
    mass = 1 - retained
    if not mass:
        return dict(
            status="blocked", gaps={}, reference_cny=None, close_relative=None,
            reason="zero_weight_mass",
        )
    reference = weighted / mass
    return dict(
        status="ok", gaps={}, reason=None, reference_cny=_value(reference),
        close_relative=_value(Fraction(close) / reference - 1),
        weight_mass=_value(mass), residual_weight=_value(retained),
    )


def _common(candles_in: list[Candle]):
    prices, adjustments, failures = [], [], defaultdict(list)
    previous = None
    scale = Fraction(1)
    with localcontext(CONTEXT):
        for c in candles_in:
            row = c.row
            units = _prints(c)
            if units is None:
                failures[_invalid(c) or "infeasible_trades"].append(row.day)
                previous = None
                continue
            if previous is not None and row.distributions:
                terms = adjustment_terms(row, previous)
                if terms is None:
                    failures["ambiguous_distribution"].append(row.day)
                else:
                    scale *= Fraction(terms[0]) / Fraction(terms[1])
                    adjustments.append(row.day)
            previous = row.close
            shares, fen = units
            prices.append(Fraction(fen, 100 * shares)*scale)
    # Express the whole path in the final day's share and price scale.
    return [p / scale for p in prices], adjustments, dict(failures)


def _diagnose(proof, rows, values, issue, audit_time):
    prices, adjusted, common = _common(rows)
    invalid_days = {d for reason, days in common.items() if reason != "ambiguous_distribution"
                    for d in days}
    native, proxy, evidence, times = [], [], [], []
    observed, derived = defaultdict(list, common), defaultdict(list, common)
    for c in rows:
        row = c.row
        layer, matches = values.get((proof["symbol"], row.day), (None, []))
        evidence.append((row.day, layer, matches))
        if row.day in invalid_days:
            continue
        try:
            native.append(_turnover(row.turnover_pct))
        except market.InputIssue as exc:
            observed[str(exc)].append(row.day)
        if issue:
            continue
        try:
            rate, stamp = _proxy(row.day, row.close, int(row.volume), matches, audit_time)
        except market.InputIssue as exc:
            derived[str(exc)].append(row.day)
        else:
            proxy.append(rate)
            times.append(stamp)
    closing = rows[-1].row.close
    # The common evidence serializes Decimal as text. Retain native types and
    # rejections so a string-valued column cannot impersonate the accepted input.
    proof = dict(proof, inputs_sha256=market._digest([
        proof["inputs_sha256"], [type(c.row.turnover_pct).__name__ for c in rows], dict(observed),
    ]))
    direct = _reference(prices, native, closing, observed)
    estimate = _reference(prices, proxy, closing, derived)
    if issue:
        estimate.update(reason=issue)
    stamp = max(times, default=None)
    estimate.update(
        latest_observed_at=stamp,
        observed_after_close=None if stamp is None else stamp > session_settle_at(rows[-1].row.day),
        inputs_sha256=market._digest([proof["inputs_sha256"], issue, evidence, dict(derived)]),
    )
    states = {direct["status"], estimate["status"]}
    return dict(
        **proof, status=states.pop() if len(states) == 1 else "partial",
        adjustment_dates=adjusted, native=direct, turnover_proxy=estimate,
    )


def _scope():
    return dict(
        version=VERSION, required_sessions=WINDOW, research_only=True, diagnostic_only=True,
        pit_verified=False, execution_eligible=False, tradability_verified=False,
        native_basis="market.daily_bar.turnover_rate / 100",
        proxy_basis="volume / matched research.valuation_history.free_shares_a",
        price_basis="daily_vwap_in_last_close_scale", weight_order="newest_to_oldest",
    )


def snapshot(db, ref, layers, release):
    audit_time = datetime.now(UTC)
    values, issue, valuation_layers = _load_shares(db, ref, release)
    results = [
        _diagnose(proof, rows, values, issue, audit_time)
        for proof, rows in candles.candle_windows(
            db, ref, layers, release, VERSION, include_turnover=True,
        )
    ]
    states = {r["status"] for r in results}
    return dict(
        **_scope(), as_of=ref.days[-1], release=release, start=ref.days[0], results=results,
        calendar_sha256=market._digest(ref.days), calendar_shortfall=WINDOW-len(ref.days),
        status=states.pop() if len(states) == 1 else "partial",
        layers=[p.parents[1].name for p in layers], valuation_layers=valuation_layers,
    )


def read(as_of: date, symbols: list[str], release: str | None = None) -> dict:
    return candles.read_window(
        as_of, symbols, release, history=WINDOW, build=snapshot, require_full_days=True,
    )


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
            **_scope(), as_of=args.as_of, status="blocked", results=[],
            reason=str(exc) if isinstance(exc, market.InputIssue) else type(exc).__name__,
        )
    print(json.dumps(report, default=str, sort_keys=True, allow_nan=False))
    return int(report["status"] == "blocked")


if __name__ == "__main__":
    raise SystemExit(main())
