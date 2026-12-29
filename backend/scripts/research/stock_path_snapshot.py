"""Read one settled stock close and its trailing sessions from a pinned warm release."""

import argparse
import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import DecimalException
from hashlib import sha256

import duckdb

from app.config.settings import settings
from app.market.stock_board import stock_board
from app.repositories.portfolio_monitoring import open_days
from app.repositories.research_monitoring import checked_release
from app.repositories.warm_layer import WarmLayerStore
from app.utils.trading_session import SHANGHAI, session_settle_at
from scripts.research.stock_path_indicators import HISTORY, Distribution, Observation, indicators

VERSION = "stock_path_v1"
MAX_SYMBOLS = 20


class InputIssue(ValueError):
    """Safe, bounded reason code for an unusable stock observation."""


def _digest(items) -> str:
    return sha256(json.dumps(items, default=str, separators=(",", ":")).encode()).hexdigest()


def _names(symbols: list[str]) -> list[str]:
    names = sorted(s.upper().strip() for s in symbols)
    if (
        not 1 <= len(names) <= MAX_SYMBOLS or len(set(names)) != len(names)
        or any(stock_board(s) is None for s in names)
    ):
        raise ValueError("expected distinct A-share symbols")
    return names


@dataclass(frozen=True)
class Reference:
    days: list[date]
    symbols: list[str]
    lifetimes: dict
    actions: dict
    statuses: dict


def reference(db, as_of: date, symbols: list[str]) -> Reference:
    """Copy only a bounded reference slice, then release the control reader."""
    names = _names(symbols)
    days = open_days(db, as_of, "SH", HISTORY)
    if not days or days[-1] != as_of or days != sorted(set(days)):
        raise InputIssue("invalid_or_missing_session")
    for exchange in {s[-2:] for s in names} - {"SH"}:
        if open_days(db, as_of, exchange, HISTORY) != days:
            raise InputIssue("inconsistent_calendars")
    lives = db.execute(
        """SELECT symbol, list_date, delist_date FROM market.security
           WHERE security_type='stock' AND exchange=right(symbol, 2)
             AND symbol IN (SELECT unnest(?))""", [names],
    ).fetchall()
    lifetime = {s: (start, end) for s, start, end in lives}
    if len(lifetime) != len(lives):
        raise InputIssue("ambiguous_security_lifetime")
    actions = defaultdict(list)
    for symbol, day, *fields in db.execute(
        """SELECT symbol, ex_date, action_type, cash_dividend, bonus_share_ratio,
                  transfer_share_ratio, rights_issue_ratio, rights_issue_price, split_ratio,
                  source_name, record_date
           FROM market.corporate_action
           WHERE symbol IN (SELECT unnest(?)) AND ex_date BETWEEN ? AND ?
           ORDER BY symbol, ex_date, source_name, action_type""",
        [names, days[0], days[-1]],
    ).fetchall():
        if day not in days:
            raise InputIssue("action_outside_calendar")
        actions[symbol, day].append(Distribution(*fields))
    statuses = defaultdict(list)
    for symbol, day, *evidence in db.execute(
        """WITH sessions AS (SELECT unnest(?) AS day)
           SELECT symbol, day, status, source_name, batch_id, trade_date,
                  effective_from, effective_to
           FROM market.security_status_event JOIN sessions
             ON trade_date <= day
                AND (trade_date=day OR day BETWEEN effective_from AND effective_to)
           WHERE symbol IN (SELECT unnest(?)) AND trade_date <= ?
             AND (trade_date >= ? OR effective_to >= ?)
           ORDER BY ALL""", [days, names, as_of, days[0], days[0]],
    ).fetchall():
        statuses[symbol, day].append(evidence)
    return Reference(days, names, lifetime, dict(actions), dict(statuses))


def _observations(db, ref: Reference, *, valuation: bool) -> tuple[dict, dict]:
    # Restrict the release views on their partition keys before joining. No
    # unbounded scan of the valuation history and no control-plane daily tail.
    keys = ",".join("?" for _ in ref.symbols)
    where = f"symbol IN ({keys}) AND trade_date BETWEEN ? AND ?"
    params = [*ref.symbols, ref.days[0], ref.days[-1]]
    bars, shares = {}, {}
    for symbol, day, *fields in db.execute(
        f"""SELECT symbol, trade_date, close, volume, amount, turnover_rate,
                   quality_status, is_suspect, is_suspended, source_name, selected_raw_id,
                   open>0 AND low>0 AND low<=open AND low<=close AND high>=open AND high>=close
            FROM market.daily_bar WHERE {where}
              AND security_type='stock' AND adjust_type='none'""", params,
    ).fetchall():
        if (symbol, day) in bars or day not in ref.days:
            raise InputIssue("duplicate_or_off_calendar_bar")
        bars[symbol, day] = fields
    if valuation:
        for symbol, day, *fields in db.execute(
            f"""SELECT symbol, trade_date, close, free_shares_a, source_name, observed_at
                FROM research.valuation_history WHERE {where}""", params,
        ).fetchall():
            if (symbol, day) in shares:
                raise InputIssue("duplicate_valuation")
            shares[symbol, day] = fields
    return bars, shares


def _session(day: date, life, bar, valuation, actions, statuses) -> Observation:
    if not life or not life[0]:
        return Observation(day, blocked="unknown_lifetime")
    if day < life[0] or (life[1] and day >= life[1]):
        return Observation(day, blocked="outside_lifetime")
    states = {event[0] for event in statuses}
    if len(states) > 1 or any(not (event[1] or "").strip() for event in statuses):
        return Observation(day, blocked="status_conflict")
    unavailable = states & {"suspended", "unlisted", "delisted"}
    if unavailable:
        if bar is not None:
            return Observation(day, blocked="status_conflict")
        return Observation(day, blocked=unavailable.pop())
    if bar is None:
        return Observation(day, blocked="missing_bar")
    close, volume, amount, pct, status, suspect, suspended, source, _, valid = bar
    if status != "trusted" or suspect is not False or not (source or "").strip() or not valid:
        return Observation(day, blocked="untrusted_bar")
    if suspended is not False:
        return Observation(day, blocked="status_conflict" if suspended else "unknown_trade_status")
    if volume == 0 or amount == 0:
        return Observation(day, blocked="no_trades")
    issue = None
    if not valuation:
        issue = "missing_valuation"
    elif valuation[0] != close:
        issue = "valuation_close_mismatch"
    elif not (valuation[2] or "").strip():
        issue = "missing_valuation_source"
    matched = None if issue else valuation[1]
    return Observation(day, close, volume, amount, pct, matched, tuple(actions), proxy_issue=issue)


def snapshot(db, ref: Reference, *, release: str, valuation: bool) -> dict:
    bars, shares = _observations(db, ref, valuation=valuation)
    results = []
    for symbol in ref.symbols:
        life = ref.lifetimes.get(symbol)
        inputs = [
            (d, life, bars.get((symbol, d)), shares.get((symbol, d)),
             ref.actions.get((symbol, d), ()), ref.statuses.get((symbol, d), ()))
            for d in ref.days
        ]
        result = indicators([_session(*args) for args in inputs])
        metrics = [
            result["momentum_60"], result["max_daily_change_20"],
            *result["convergence_120"].values(),
            *result["turnover_std_60"].values(),
        ]
        count = sum(v is not None for v in metrics)
        status = "ok" if count == len(metrics) else "partial" if count else "blocked"
        results.append(dict(
            symbol=symbol, status=status, inputs_sha256=_digest([VERSION, symbol, inputs]),
            **result,
        ))
    states = {r["status"] for r in results}
    return dict(
        version=VERSION, research_only=True, pit_verified=False, tradability_verified=False,
        status=states.pop() if len(states) == 1 else "partial",
        release=release, as_of=ref.days[-1], start=ref.days[0],
        calendar_sha256=_digest(ref.days), missing_sessions=HISTORY-len(ref.days),
        native_turnover="market.daily_bar.turnover_rate / 100",
        turnover_proxy="volume / matched research.valuation_history.free_shares_a",
        valuation_available=valuation, results=results,
    )


def read(as_of: date, symbols: list[str], release: str | None = None) -> dict:
    if type(as_of) is not date or datetime.now(SHANGHAI) < session_settle_at(as_of):
        raise InputIssue("session_not_settled")
    store = WarmLayerStore()
    tag = checked_release(store, release, "market", "daily_bar")
    valuation = bool(store.table_globs("research", "valuation_history", tag))
    if valuation:
        checked_release(store, tag, "research", "valuation_history")
    limits = {"threads": 1, "memory_limit": "256MB", "max_temp_directory_size": "0B"}
    with duckdb.connect(str(settings.metadata_db_path), read_only=True, config=limits) as control:
        control.execute("BEGIN TRANSACTION")
        ref = reference(control, as_of, symbols)
        control.execute("COMMIT")
    with store.connect(release_tag=tag, attach_control=False) as db:
        db.execute("SET memory_limit='768MB'; SET max_temp_directory_size='0B'")
        return snapshot(db, ref, release=tag, valuation=valuation)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", required=True, type=date.fromisoformat)
    parser.add_argument("--symbol", required=True, action="append")
    parser.add_argument("--release-tag")
    args = parser.parse_args(argv)
    try:
        names = _names(args.symbol)
    except ValueError:
        parser.error(f"expected 1..{MAX_SYMBOLS} distinct A-share symbols")
    try:
        result = read(args.as_of, names, args.release_tag)
    except (duckdb.Error, OSError, ValueError, DecimalException) as exc:
        result = dict(
            version=VERSION, as_of=args.as_of, research_only=True, status="blocked",
            reason=str(exc) if isinstance(exc, InputIssue) else type(exc).__name__, results=[],
        )
    print(json.dumps(result, default=str, sort_keys=True, allow_nan=False))
    return int(result["status"] == "blocked")


if __name__ == "__main__":
    raise SystemExit(main())
