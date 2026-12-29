"""Read one settled stock close and its trailing sessions from a pinned warm release."""

import argparse
import json
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal, DecimalException
from hashlib import sha256
from typing import NamedTuple

import duckdb

from app.config.settings import settings
from app.market.stock_board import stock_board
from app.repositories.portfolio_monitoring import open_days
from app.repositories.research_monitoring import checked_release
from app.repositories.warm_layer import WarmLayerStore
from app.utils.trading_session import SHANGHAI, session_settle_at
from scripts.research.daily_bar_inventory import daily_bar_layers
from scripts.research.stock_path_indicators import (
    HISTORY,
    Distribution,
    Observation,
    indicators,
    valid_source,
)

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


def reference(db, as_of: date, symbols: list[str], *, history: int = HISTORY) -> Reference:
    """Copy only a bounded reference slice, then release the control reader."""
    names = _names(symbols)
    if type(history) is not int or not 1 <= history <= HISTORY:
        raise InputIssue("invalid_session_count")
    days = open_days(db, as_of, "SH", history)
    if not days or days[-1] != as_of or days != sorted(set(days)):
        raise InputIssue("invalid_or_missing_session")
    for exchange in {s[-2:] for s in names} - {"SH"}:
        if open_days(db, as_of, exchange, history) != days:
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


class StockBar(NamedTuple):
    close: Decimal
    volume: Decimal
    amount: Decimal
    turnover_pct: Decimal | None
    quality: str
    suspect: bool
    suspended: bool
    source: str
    raw_id: int | None
    valid_ohlc: bool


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
        bars[symbol, day] = StockBar(*fields)
    if valuation:
        for symbol, day, *fields in db.execute(
            f"""SELECT symbol, trade_date, close, free_shares_a, source_name, observed_at
                FROM research.valuation_history WHERE {where}""", params,
        ).fetchall():
            if (symbol, day) in shares:
                raise InputIssue("duplicate_valuation")
            shares[symbol, day] = fields
    return bars, shares


def session(day: date, life, bar: StockBar | None, valuation, actions, statuses) -> Observation:
    if not life or not life[0]:
        return Observation(day, blocked="unknown_lifetime")
    if day < life[0] or (life[1] and day >= life[1]):
        return Observation(day, blocked="outside_lifetime")
    states = {event[0] for event in statuses}
    if len(states) > 1 or any(not valid_source(event[1]) for event in statuses):
        return Observation(day, blocked="status_conflict")
    unavailable = states & {"suspended", "unlisted", "delisted"}
    if unavailable:
        if bar is not None:
            return Observation(day, blocked="status_conflict")
        return Observation(day, blocked=unavailable.pop())
    if bar is None:
        return Observation(day, blocked="missing_bar")
    close, volume, amount, pct, status, suspect, suspended, source, _, valid = bar
    if status != "trusted" or suspect is not False or not valid_source(source) or not valid:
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
    elif not valid_source(valuation[2]):
        issue = "missing_valuation_source"
    matched = None if issue else valuation[1]
    return Observation(day, close, volume, amount, pct, matched, tuple(actions), proxy_issue=issue)


def _archived_review(db, ref, valuation, shares, samples, results) -> dict:
    from scripts.ingest.eastmoney import valuation_share_evidence as evidence

    days = sorted({d for item in results for d in item["gaps"].get("missing_valuation", [])})
    report = dict(
        version=evidence.VERSION, research_only=True, pit_verified=False,
        execution_eligible=False, published=False, results=[],
    )
    try:
        checked = evidence.review(db, days, ref.symbols, valuation=valuation)
    except (duckdb.Error, evidence.Rejected):
        return dict(report, reason="review_unavailable", unreviewed_dates=days)
    report["receipts"] = checked.receipts
    report["unreviewed_dates"] = [
        r["trade_date"] for r in checked.receipts if r.get("reason") == "outside_review_limit"
    ]
    report["missing_archive"] = [
        row["trade_date"] for row in checked.receipts if row["status"] == "missing_archive"
    ]
    compatible_days = set()
    for original in results:
        symbol = original["symbol"]
        missing = set(original["gaps"].get("missing_valuation", []))
        if not missing:
            continue
        if any(s == symbol and value[2] != evidence.SOURCE for (s, _), value in shares.items()):
            report["results"].append(dict(symbol=symbol, reason="different_published_source"))
            continue
        compatible_days.update(missing)
        used, rows = [], []
        for row in samples[symbol]:
            share = checked.shares.get((symbol, row.day))
            if share and row.day in missing and share.close == row.close:
                used.append(row.day)
                row = replace(row, matched_shares=share.free_shares_a, proxy_issue=None)
            rows.append(row)
        extra = indicators(rows)
        problems = {}
        for issue in ("volume_above_matched_shares", "invalid_share_count"):
            for day in set(extra["gaps"].get(issue, ())) & missing:
                problems[day] = issue
        for record in checked.receipts:
            day = record["trade_date"]
            if day in missing and day not in used:
                reason = record.get("reason", record["status"])
                problems[day] = "no_matching_share" if reason == "reviewed" else reason
        proof = [r for r in checked.receipts if r["trade_date"] in used]
        report["results"].append(dict(
            symbol=symbol, inputs_sha256=_digest([
                evidence.VERSION, original["inputs_sha256"], proof,
            ]),
            reviewed_dates=sorted(missing - problems.keys()),
            unresolved_dates=sorted(problems),
            issues=[dict(trade_date=d, reason=problems[d]) for d in sorted(problems)],
            contiguous_sessions=extra["contiguous_sessions"]["turnover_proxy"],
            turnover_proxy_std_60=extra["turnover_std_60"]["turnover_proxy"],
            turnover_proxy_convergence_120=extra["convergence_120"]["turnover_proxy"],
        ))
    # A past date without an archive is only worth checking if at least one
    # requested stock can use this provider. Never instantiate the collector.
    today = datetime.now(SHANGHAI).date()
    report["collection_hint"] = dict(
        module="scripts.ingest.eastmoney.collect_historical_valuations",
        date_argument="--trade-date", dataset=evidence.DATASET, raw_only=True, executed=False,
        candidate_dates=[
            d for d in report["missing_archive"] if d in compatible_days and d < today
        ],
        before_shanghai_date=today, recheck_tasks_and_release=True, requires_write_lock=True,
    )
    return report


def snapshot(
    db, ref: Reference, *, release: str, valuation: bool, review_archived_shares: bool = False,
) -> dict:
    bars, shares = _observations(db, ref, valuation=valuation)
    ids = Counter(b.raw_id for b in bars.values() if type(b.raw_id) is int and b.raw_id > 0)
    results, samples = [], {}
    for symbol in ref.symbols:
        life = ref.lifetimes.get(symbol)
        inputs = [
            (d, life, bars.get((symbol, d)), shares.get((symbol, d)),
             ref.actions.get((symbol, d), ()), ref.statuses.get((symbol, d), ()))
            for d in ref.days
        ]
        samples[symbol] = []
        conflicts, missing_ids = [], []
        for args in inputs:
            day, _, bar, *_ = args
            if bar is not None and bar.raw_id is None:
                missing_ids.append(day)
            if bar is not None and bar.raw_id is not None and (
                type(bar.raw_id) is not int or bar.raw_id <= 0 or ids[bar.raw_id] != 1
            ):
                conflicts.append(day)
                samples[symbol].append(Observation(day, blocked="invalid_or_reused_raw_id"))
            else:
                samples[symbol].append(session(*args))
        result = indicators(samples[symbol])
        metrics = [
            result["momentum_60"], result["max_daily_change_20"],
            *result["convergence_120"].values(),
            *result["turnover_std_60"].values(),
        ]
        count = sum(v is not None for v in metrics)
        status = "ok" if count == len(metrics) else "partial" if count else "blocked"
        proof = [VERSION, symbol, inputs]
        if conflicts:
            proof.append(conflicts)
        results.append(dict(
            symbol=symbol, status=status, inputs_sha256=_digest(proof),
            missing_raw_id_dates=missing_ids,
            **result,
        ))
    states = {r["status"] for r in results}
    report = dict(
        version=VERSION, research_only=True, pit_verified=False, tradability_verified=False,
        status=states.pop() if len(states) == 1 else "partial",
        release=release, as_of=ref.days[-1], start=ref.days[0],
        calendar_sha256=_digest(ref.days), missing_sessions=HISTORY-len(ref.days),
        native_turnover="market.daily_bar.turnover_rate / 100",
        turnover_proxy="volume / matched research.valuation_history.free_shares_a",
        valuation_available=valuation, results=results,
    )
    if review_archived_shares:
        report["archived_review"] = _archived_review(db, ref, valuation, shares, samples, results)
    return report


def _check_valuation_chain(store, tag: str) -> None:
    """Check legacy declarations too. A missing recent delta can hide behind an older one."""
    chain = list(store.release_lineage(tag))
    if store.base_release_tag and store.base_release_tag not in chain:
        chain.append(store.base_release_tag)
    for parent in chain:
        folder = store.release_path(parent)
        summary = json.loads((folder / "export_summary.json").read_text("utf-8"))
        if "checkpoint" in summary:
            # table_globs already checked the inventory of every indexed layer.
            layers = summary["checkpoint"]["tables"].get("research.valuation_history", [])
            if layers and store.table_mode_for(
                layers[-1]["tag"], "research", "valuation_history",
            ) == "snapshot":
                break
            continue
        for item in summary.get("tables", []):
            if (
                isinstance(item, dict) and item.get("schema") == "research"
                and item.get("table") == "valuation_history"
            ):
                path = folder / "research" / "valuation_history"
                if not any(path.rglob("*.parquet")):
                    raise InputIssue("missing_declared_valuation")
                if item.get("mode") == "snapshot":
                    return


def read(
    as_of: date, symbols: list[str], release: str | None = None, *,
    review_archived_shares: bool = False,
) -> dict:
    if type(as_of) is not date or datetime.now(SHANGHAI) < session_settle_at(as_of):
        raise InputIssue("session_not_settled")
    if release is not None and not release.strip():
        raise InputIssue("empty_release_tag")
    store = WarmLayerStore()
    try:
        tag = checked_release(store, release, "market", "daily_bar")
        daily_bar_layers(store, tag)
    except (KeyError, TypeError, ValueError, AttributeError, OSError) as exc:
        raise InputIssue("invalid_daily_bar_inventory") from exc
    valuation = bool(store.table_globs("research", "valuation_history", tag))
    if valuation:
        checked_release(store, tag, "research", "valuation_history")
    if review_archived_shares:
        _check_valuation_chain(store, tag)
    limits = {"threads": 1, "memory_limit": "256MB", "max_temp_directory_size": "0B"}
    with duckdb.connect(str(settings.metadata_db_path), read_only=True, config=limits) as control:
        control.execute("BEGIN TRANSACTION")
        ref = reference(control, as_of, symbols)
        control.execute("COMMIT")
    with store.connect(release_tag=tag, attach_control=False) as db:
        db.execute("SET memory_limit='768MB'; SET max_temp_directory_size='0B'")
        return snapshot(
            db, ref, release=tag, valuation=valuation,
            review_archived_shares=review_archived_shares,
        )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", required=True, type=date.fromisoformat)
    parser.add_argument("--symbol", required=True, action="append")
    parser.add_argument("--release-tag")
    parser.add_argument(
        "--review-archived-shares", action="store_true",
        help="Compare a separate proxy from reviewed local evidence. Never publish or fetch.",
    )
    args = parser.parse_args(argv)
    try:
        names = _names(args.symbol)
    except ValueError:
        parser.error(f"expected 1..{MAX_SYMBOLS} distinct A-share symbols")
    try:
        result = read(
            args.as_of, names, args.release_tag, review_archived_shares=args.review_archived_shares,
        )
    except (duckdb.Error, OSError, ValueError, DecimalException) as exc:
        result = dict(
            version=VERSION, as_of=args.as_of, research_only=True, status="blocked",
            reason=str(exc) if isinstance(exc, InputIssue) else type(exc).__name__, results=[],
        )
    print(json.dumps(result, default=str, sort_keys=True, allow_nan=False))
    return int(result["status"] == "blocked")


if __name__ == "__main__":
    raise SystemExit(main())
