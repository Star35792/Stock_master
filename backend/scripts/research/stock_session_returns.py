"""One settled session. Sixty overnight / daytime observations, without trading rules."""

import argparse
import json
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal, DecimalException, localcontext
from fractions import Fraction
from itertools import product
from math import prod
from typing import NamedTuple

import duckdb

from scripts.research import stock_candle_snapshot as candles, stock_path_snapshot as market
from scripts.research.stock_candles import Candle, _invalid
from scripts.research.stock_path_indicators import CONTEXT, adjustment_terms

VERSION = "stock_session_returns_v1"
WINDOW, MAX_SYMBOLS = 60, 8
HISTORY = WINDOW + 1


class Move(NamedTuple):
    day: date
    overnight: Fraction | None
    daytime: Fraction | None

    @property
    def close_return(self):
        if self.overnight is None or self.daytime is None:
            return None
        return (1 + self.overnight) * (1 + self.daytime) - 1


def decompose(rows: list[Candle]) -> tuple[list[Move], dict]:
    """The first day supplies a close and a daytime return, never a synthetic overnight."""
    days = [c.row.day for c in rows]
    if (not 1 <= len(days) <= HISTORY or any(type(d) is not date or d.weekday() >= 5 for d in days)
            or days != sorted(set(days))):
        raise market.InputIssue("invalid_calendar")
    moves, gaps = [], defaultdict(list)
    previous = None
    with localcontext(CONTEXT):
        for candle in rows:
            row = candle.row
            problem = _invalid(candle)
            if problem:
                gaps[problem].append(row.day)
                moves.append(Move(row.day, None, None))
                previous = None
                continue
            overnight = None
            if previous is not None:
                terms = adjustment_terms(row, previous)
                if terms is None:
                    gaps["ambiguous_distribution"].append(row.day)
                else:
                    factor = Fraction(terms[0]) / Fraction(terms[1])
                    overnight = Fraction(candle.open) * factor / Fraction(previous) - 1
            daytime = Fraction(row.close) / Fraction(candle.open) - 1
            moves.append(Move(row.day, overnight, daytime))
            previous = row.close
    return moves, dict(gaps)


def _value(x):
    if x is None:
        return None
    with localcontext(CONTEXT):
        return format(Decimal(x.numerator) / Decimal(x.denominator), ".24g")


def _compound(changes):
    if len(changes) != WINDOW or None in changes:
        return None
    return _value(prod(1+x for x in changes) - 1)


def _ranks(values):
    """Twice the exact average (one-based) rank. No rounding before tie detection."""
    rank, before = {}, 0
    for x, count in sorted(Counter(values).items()):
        rank[x] = 2*before + count + 1
        before += count
    return [rank[x] for x in values]


def _pearson(left, right):
    n = len(left)
    sx, sy = sum(left), sum(right)
    vx = n * sum(x*x for x in left) - sx*sx
    vy = n * sum(y*y for y in right) - sy*sy
    if not vx or not vy:
        return None
    xy = n * sum(x*y for x, y in zip(left, right, strict=True)) - sx*sy
    squared = Fraction(xy*xy, vx*vy)
    with localcontext(CONTEXT):
        magnitude = (Decimal(squared.numerator) / Decimal(squared.denominator)).sqrt()
        return format(-magnitude if xy < 0 else magnitude, ".24g")


def _relation(days, left, right):
    missing = [
        day for day, a, b in zip(days, left, right, strict=True) if a is None or b is None
    ]
    result = dict(
        missing_target_dates=missing, available_pairs=len(days)-len(missing),
        pearson=None, spearman=None,
    )
    if len(days) != WINDOW or missing:
        return dict(result, blocker="incomplete_pairs")
    coefficient = _pearson(left, right)
    if coefficient is None:
        return dict(result, blocker="constant_series")
    result.update(pearson=coefficient, spearman=_pearson(_ranks(left), _ranks(right)))
    return dict(result, blocker=None)


def _pair(left, right, series):
    x, y = series[left], series[right]
    targets = [p.day for p in y[1:]]
    return dict(
        from_symbol=left, to_symbol=right,
        overnight_to_daytime=_relation(
            targets, [p.overnight for p in x[1:]], [p.daytime for p in y[1:]],
        ),
        prior_daytime_to_overnight=_relation(
            targets, [p.daytime for p in x[:-1]], [p.overnight for p in y[1:]],
        ),
    )


def _summary(proof, moves, gaps):
    today, observations = moves[-1], moves[1:]
    compounded = dict(
        overnight=_compound([p.overnight for p in observations]),
        daytime=_compound([p.daytime for p in observations]),
        close_to_close=_compound([p.close_return for p in observations]),
    )
    return dict(
        **proof, gaps=gaps, compounded_60=compounded,
        current=dict(overnight=_value(today.overnight), daytime=_value(today.daytime),
                     close_to_close=_value(today.close_return)),
        missing_overnight_dates=[p.day for p in observations if p.overnight is None],
        missing_daytime_dates=[p.day for p in observations if p.daytime is None],
    )


def _scope():
    return dict(
        version=VERSION, window=WINDOW, research_only=True, diagnostic_only=True,
        execution_eligible=False, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, adjust_type="none",
    )


def snapshot(db, ref, layers, release):
    results, series = [], {}
    for proof, rows in candles.candle_windows(db, ref, layers, release, VERSION):
        moves, gaps = decompose(rows)
        series[proof["symbol"]] = moves
        results.append(_summary(proof, moves, gaps))
    pairs = [_pair(x, y, series) for x, y in product(series, repeat=2)]
    complete = all(
        p["overnight_to_daytime"]["blocker"] is None
        and p["prior_daytime_to_overnight"]["blocker"] is None for p in pairs
    )
    any_current = any(r["current"]["daytime"] is not None for r in results)
    return dict(
        **_scope(), as_of=ref.days[-1], release=release, start=ref.days[0],
        first_target=ref.days[1] if len(ref.days) > 1 else None,
        status="ok" if complete else "partial" if any_current else "blocked",
        calendar_shortfall=HISTORY-len(ref.days), calendar_sha256=market._digest(ref.days),
        inputs_sha256=market._digest([VERSION, [r["inputs_sha256"] for r in results]]),
        layers=[p.parents[1].name for p in layers], results=results, pairs=pairs,
    )


def read(as_of: date, symbols: list[str], release: str | None = None) -> dict:
    if len(symbols) > MAX_SYMBOLS:
        raise market.InputIssue("too_many_symbols")
    return candles.read_window(
        as_of, symbols, release, history=HISTORY, build=snapshot, require_full_days=True,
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
            **_scope(), as_of=args.as_of, status="blocked", results=[], pairs=[],
            reason=str(exc) if isinstance(exc, market.InputIssue) else type(exc).__name__,
        )
    print(json.dumps(report, default=str, sort_keys=True, allow_nan=False))
    return int(report["status"] == "blocked")


if __name__ == "__main__":
    raise SystemExit(main())
