"""Bounded, fixed-membership stock panels for one settled research observation."""

import argparse
import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date
from decimal import DecimalException

import duckdb

from scripts.research import (
    stock_candle_snapshot as candles,
    stock_path_snapshot as market,
    stock_session_returns as sessions,
)
from scripts.research.stock_activity import _prints
from scripts.research.stock_candles import Candle, _invalid


def status(states):
    kinds = set(states)
    return kinds.pop() if len(kinds) == 1 else "partial"


def _checked(candle):
    if _invalid(candle) or _prints(candle) is not None:
        return candle
    return Candle(replace(candle.row, blocked="inconsistent_prints"))


def check_sample(ref, minimum, history):
    if len(ref.symbols) < minimum:
        raise market.InputIssue("too_few_peers")
    if (any(type(s) is not str for s in ref.symbols)
            or ref.symbols != market._names(ref.symbols)):
        raise market.InputIssue("invalid_peer_sample")
    if (not 1 <= len(ref.days) <= history
            or any(type(d) is not date or d.weekday() >= 5 for d in ref.days)
            or ref.days != sorted(set(ref.days))):
        raise market.InputIssue("invalid_calendar")


def run(description, read, scope, argv):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--as-of", required=True, type=date.fromisoformat)
    parser.add_argument("--symbol", required=True, action="append")
    parser.add_argument("--release-tag")
    args = parser.parse_args(argv)
    try:
        report = read(args.as_of, args.symbol, args.release_tag)
    except (duckdb.Error, OSError, ValueError, DecimalException) as exc:
        report = dict(
            **scope(), as_of=args.as_of, status="blocked", inputs=[], panels={},
            reason=str(exc) if isinstance(exc, market.InputIssue) else type(exc).__name__,
        )
    print(json.dumps(report, default=str, sort_keys=True, allow_nan=False))
    return int(report["status"] == "blocked")


@dataclass(frozen=True)
class Study:
    version: str
    window: int
    components: tuple[str, ...]
    analyze: Callable
    minimum: int = 3

    def scope(self):
        return dict(
            version=self.version, window=self.window, research_only=True, diagnostic_only=True,
            execution_eligible=False, pit_verified=False, tradability_verified=False,
            survivorship_bias_resolved=False, adjust_type="none", universe="fixed_user_sample",
        )

    def _panel(self, series, dates, component):
        columns, missing = {}, {}
        for symbol, moves in series.items():
            values = [getattr(move, component) for move in moves]
            columns[symbol] = values
            missing[symbol] = [d for d, x in zip(dates, values, strict=True) if x is None]
        coverage = dict(missing_dates=missing, target_shortfall=self.window-len(dates))
        if len(dates) != self.window or any(missing.values()):
            return dict(**coverage, status="blocked", blocker="incomplete_panel", results=[])
        return dict(**coverage, **self.analyze(dates, columns))

    def snapshot(self, db, ref, layers, release):
        check_sample(ref, self.minimum, self.window+1)
        inputs, series = [], {}
        dates = ref.days[-self.window:]
        for proof, rows in candles.candle_windows(db, ref, layers, release, self.version):
            moves, gaps = sessions.decompose([_checked(c) for c in rows])
            inputs.append(dict(**proof, gaps=gaps))
            series[proof["symbol"]] = moves[-self.window:]
        if list(series) != ref.symbols:
            raise market.InputIssue("inconsistent_peer_membership")
        panels = {k: self._panel(series, dates, k) for k in self.components}
        return dict(
            **self.scope(), status=status(p["status"] for p in panels.values()),
            as_of=ref.days[-1], start=ref.days[0], first_target=dates[0], inputs=inputs,
            calendar_shortfall=self.window+1-len(ref.days),
            calendar_sha256=market._digest(ref.days),
            inputs_sha256=market._digest([self.version, inputs]),
            release=release, layers=[p.parents[1].name for p in layers], panels=panels,
        )

    def read(self, as_of: date, symbols: list[str], release: str | None = None) -> dict:
        if len(symbols) < self.minimum:
            raise market.InputIssue("too_few_peers")
        return candles.read_window(
            as_of, symbols, release, history=self.window+1, build=self.snapshot,
            require_full_days=True,
        )

    def cli(self, description, argv):
        return run(description, self.read, self.scope, argv)
