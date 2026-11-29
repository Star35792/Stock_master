"""Compare the 10- and 20-return rankings on the same previously observed stock pools."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from hashlib import sha256
from itertools import islice
from pathlib import Path
from statistics import mean

import duckdb

from app.config.settings import settings
from scripts.research.audit_stock_signal_lookback import (
    SHORT_SESSIONS,
    _action_symbols,
    _complete_histories,
    _history_digest,
    _ordered_lineage,
    _price_history,
    _signal,
)
from scripts.research.challenge_conditional_fill_paths import (
    BUY_BUDGET,
    INITIAL_CASH,
    LOT,
    VALID_OPENS,
    one_lot_buy_reserve,
)
from scripts.research.challenge_stock_factor_increment import (
    EXECUTION_DAYS,
    HORIZONS,
    _future_sessions,
    _label_inputs,
    _label_prices,
    _measure,
)
from scripts.research.freeze_stock_condition_candidates import (
    CENT,
    LOOKBACK,
    PICKS,
    SHANGHAI,
    Signals,
    _rank_signals,
    _sessions,
)

BASELINE = LOOKBACK - 1
CHALLENGER = SHORT_SESSIONS - 1
TOUCH_HORIZONS = (1, VALID_OPENS)


@dataclass(frozen=True)
class BatchEvidence:
    count: int
    sha256: str
    candidate_raw_ids: dict[str, tuple[int, ...]]
    candidate_sha256: str


@dataclass(frozen=True)
class WindowPair:
    sessions: tuple[date, ...]
    shared_pool: int
    shared_price_sha256: str
    candidates: dict[int, tuple[Signals, ...]]
    batch_evidence: BatchEvidence | None = None
    affordable_candidates: dict[int, tuple[tuple[int, Signals], ...]] | None = None


def _completed_batches(
    db: duckdb.DuckDBPyConnection, sessions: tuple[date, ...], cutoff: datetime,
) -> dict[int, tuple[int, datetime]]:
    return {
        raw_id: (batch_id, finished)
        for raw_id, batch_id, finished in db.execute("""
            SELECT r.id, b.id, b.finished_at
            FROM raw.daily_bar r JOIN raw.import_batch b
              ON r.batch_id=b.id AND r.source_name=b.source_name
            WHERE r.trade_date IN (SELECT unnest(?)) AND r.security_type='stock'
              AND r.adjust_type='none' AND b.status IN ('success', 'partial')
              AND r.imported_at >= timezone('Asia/Shanghai',
                                             r.trade_date::TIMESTAMP + interval '15:30')
              AND b.started_at <= r.imported_at AND r.imported_at <= b.finished_at
              AND b.finished_at < ?
        """, [list(sessions), cutoff]).fetchall()
    }


def _candidate_raw_digest(rows: list[tuple]) -> str:
    def canonical(value):
        return str(value.normalize()) if isinstance(value, Decimal) else str(value)

    encoded = json.dumps(
        [[canonical(value) for value in row] for row in sorted(rows)],
        separators=(",", ":"),
    ).encode()
    return sha256(encoded).hexdigest()


def _affordable_seats(ranked: list[Signals], execution: date) -> tuple[tuple[int, Signals], ...]:
    eligible = (
        (rank, signal)
        for rank, signal in enumerate(ranked, start=1)
        if signal.technical_limit >= CENT
        and one_lot_buy_reserve(signal.symbol, execution, signal.technical_limit) <= BUY_BUDGET
    )
    return tuple(islice(eligible, PICKS))


def freeze_pair(
    db: duckdb.DuckDBPyConnection, execution: date, cutoff: datetime,
    *, require_completed_batches: bool = False, include_affordable_seats: bool = False,
) -> WindowPair:
    sessions = _sessions(db, execution, cutoff)
    complete = _complete_histories(_price_history(db, sessions, cutoff), sessions)
    actions = _action_symbols(db, sessions, cutoff)
    batches = _completed_batches(db, sessions, cutoff) if require_completed_batches else None
    long_signals, short_signals, shared_histories = [], [], {}
    for symbol, history in complete.items():
        if symbol in actions or not all(map(_ordered_lineage, history)):
            continue
        if batches is not None and any(row[4] not in batches for row in history):
            continue
        baseline = _signal(symbol, history)
        challenger = _signal(symbol, history[-SHORT_SESSIONS:])
        if baseline is None or challenger is None:
            continue
        shared_histories[symbol] = history
        long_signals.append(baseline)
        short_signals.append(challenger)

    candidates = {}
    affordable = {} if include_affordable_seats else None
    if len(shared_histories) >= PICKS:
        for lookback, signals in ((BASELINE, long_signals), (CHALLENGER, short_signals)):
            ranked, _, _ = _rank_signals(signals)
            candidates[lookback] = tuple(ranked[:PICKS])
            if affordable is not None:
                affordable[lookback] = _affordable_seats(ranked, execution)
    evidence = None
    if batches is not None:
        used = sorted({batches[row[4]] for rows in shared_histories.values() for row in rows})
        encoded = json.dumps(used, default=str, separators=(",", ":")).encode()
        candidate_raw_ids = {
            symbol: tuple(row[4] for row in shared_histories[symbol])
            for symbol in sorted({s.symbol for group in candidates.values() for s in group})
        }
        candidate_rows = []
        for symbol in candidate_raw_ids:
            for row in shared_histories[symbol]:
                _, day, close, amount, raw_id, _, imported, op, high, low, volume, *_, source = row
                candidate_rows.append(
                    (raw_id, symbol, day, op, high, low, close, volume, amount, imported,
                     source, *batches[raw_id]),
                )
        evidence = BatchEvidence(
            len(used), sha256(encoded).hexdigest(), candidate_raw_ids,
            _candidate_raw_digest(candidate_rows),
        )
    return WindowPair(
        sessions, len(shared_histories), _history_digest(shared_histories), candidates, evidence,
        affordable,
    )


def _missing_price_reason(
    days: tuple[date, ...], prices: dict, actions: set[date], unverified: set[date],
) -> str | None:
    if actions.intersection(days):
        return "corporate_action"
    if unverified.intersection(days):
        return "unverified_postclose_price"
    if any(day not in prices for day in days):
        return "missing_price"
    return None


def _labels(
    forward: tuple[date, ...], prices: dict, actions: set[date], limit: Decimal,
    unverified: set[date],
) -> dict[int, dict]:
    results = {}
    for horizon in sorted(set(HORIZONS) | set(TOUCH_HORIZONS)):
        days = forward[:horizon]
        value = _measure(days, prices, actions, limit)
        reason = _missing_price_reason(days, prices, actions, unverified) if value is None else None
        label = {"missing_reason": reason}
        if horizon in HORIZONS:
            label["open_to_close"] = value[0] if value is not None else None
        if horizon in TOUCH_HORIZONS:
            label["price_touched"] = value[1] if value is not None else None
        results[horizon] = label
    return results


def _touch_path(
    forward: tuple[date, ...], prices: dict, actions: set[date], limit: Decimal,
    unverified: set[date],
) -> dict:
    for index, day in enumerate(forward[:VALID_OPENS]):
        if reason := _missing_price_reason((day,), prices, actions, unverified):
            return {"status": "unknown", "blocked_day": day, "missing_reason": reason}
        opening, low, _ = prices[day]
        if low > limit:
            continue
        relation = (
            "open_below" if opening < limit else "open_at" if opening == limit
            else "intraday_below" if low < limit else "intraday_at"
        )
        result = {
            "status": "touched", "first_touch": day, "first_touch_session": index + 1,
            "relation": relation, "opening_price": opening, "daily_low": low,
        }
        for name, end_index, field in [
            ("next_open", index + 1, 0), ("fifth_close", len(forward) - 1, 2),
        ]:
            end = forward[end_index]
            reason = _missing_price_reason(
                forward[index:end_index + 1], prices, actions, unverified,
            )
            price = prices[end][field] if reason is None else None
            result[name] = {
                "date": end, "missing_reason": reason, "price": price,
                "relative_to_limit": price / limit - 1 if price is not None else None,
            }
        return result
    return {"status": "not_touched"}


def _add_touch_paths(groups: dict, paths: dict) -> None:
    for group in groups.values():
        states = Counter()
        outcomes = {name: {"known": 0, "below_limit": 0} for name in ("next_open", "fifth_close")}
        for seat in group["candidates"]:
            path = paths[seat["symbol"], seat["technical_limit"]]
            seat["touch_path"] = path
            states[path.get("relation", path["status"])] += 1
            for name, counts in outcomes.items():
                if label := path.get(name):
                    distance = label["relative_to_limit"]
                    counts["known"] += distance is not None
                    counts["below_limit"] += distance is not None and distance < 0
        group["touch_path"] = {"first_touch_counts": dict(states), **outcomes}


def _group_report(keys: tuple[tuple[str, Decimal], ...], labels: dict) -> dict:
    price = {}
    for horizon in HORIZONS:
        values = [labels[key][horizon]["open_to_close"] for key in keys]
        known = [value for value in values if value is not None]
        price[horizon] = {
            "known": len(known),
            "mean_open_to_close": mean(known) if len(known) == PICKS else None,
        }
    return {
        "selected": PICKS,
        "candidates": [
            {"symbol": symbol, "technical_limit": limit, "labels": labels[symbol, limit]}
            for symbol, limit in keys
        ],
        "price": price,
        "touch": _touch_counts(keys, labels),
    }


def _touch_counts(keys: tuple[tuple[str, Decimal], ...], labels: dict) -> dict:
    touch = {}
    for horizon in TOUCH_HORIZONS:
        values = [labels[key][horizon]["price_touched"] for key in keys]
        touch[horizon] = {
            "known": sum(value is not None for value in values),
            "hit": sum(value is True for value in values),
        }
    return touch


def _touch_delta(
    short_keys: set[tuple[str, Decimal]], long_keys: set[tuple[str, Decimal]],
    labels: dict, horizon: int,
) -> dict[str, Decimal]:
    short_only = [labels[key][horizon]["price_touched"] for key in short_keys - long_keys]
    long_only = [labels[key][horizon]["price_touched"] for key in long_keys - short_keys]
    hit_delta = sum(value is True for value in short_only) - sum(
        value is True for value in long_only
    )
    # An identical stock and limit has the same label in both groups, even when unknown.
    return {
        "lower": Decimal(hit_delta - long_only.count(None)) / PICKS,
        "upper": Decimal(hit_delta + short_only.count(None)) / PICKS,
    }


def one_lot_budget_report(
    keys: dict[int, tuple[tuple[str, Decimal], ...]], target: date, *, labels: dict | None = None,
) -> dict:
    long_keys, short_keys = set(keys[BASELINE]), set(keys[CHALLENGER])
    reserves = {key: one_lot_buy_reserve(key[0], target, key[1]) for key in long_keys | short_keys}
    affordable = {key for key, reserve in reserves.items() if reserve <= BUY_BUDGET}
    seats = {
        key: {"symbol": key[0], "technical_limit": key[1], "reserve": reserve,
              "within_budget": key in affordable}
        for key, reserve in reserves.items()
    }
    groups = {}
    for n, group in keys.items():
        groups[n] = {
            "selected": len(group),
            "within_budget": sum(key in affordable for key in group),
            "candidates": [seats[key] for key in group],
        }
    result = {"budget": BUY_BUDGET, "lot": LOT, "fee_date": target, "groups": groups}
    if labels is not None:
        joint = {
            key: {h: {"price_touched": key in affordable and labels[key][h]["price_touched"]}
                  for h in TOUCH_HORIZONS}
            for key in seats
        }
        for n, group in keys.items():
            groups[n]["touch"] = _touch_counts(group, joint)
        result["challenger_minus_baseline"] = {
            h: _touch_delta(short_keys, long_keys, joint, h) for h in TOUCH_HORIZONS
        }
    return result


def evaluate_frozen_groups(
    db: duckdb.DuckDBPyConnection, keys: dict[int, tuple[tuple[str, Decimal], ...]],
    forward: tuple[date, ...], observed_at: datetime, *, require_postclose_lineage: bool = False,
) -> dict:
    union = set(keys[BASELINE]) | set(keys[CHALLENGER])
    # Freeze both top fours before querying any outcome. A missing label never changes a seat.
    symbols = tuple(sorted({s for s, _ in union}))
    if require_postclose_lineage:
        prices, actions, unverified = _label_inputs(
            db, symbols, forward, observed_at, require_postclose_lineage=True,
        )
    else:
        prices, actions = _label_prices(db, symbols, forward, observed_at)
        unverified = {}
    labels = {
        (s, limit): _labels(
            forward, prices.get(s, {}), actions.get(s, set()), limit, unverified.get(s, set()),
        )
        for s, limit in union
    }
    groups = {n: _group_report(group_keys, labels) for n, group_keys in keys.items()}
    price_delta = {}
    for horizon in HORIZONS:
        baseline = groups[BASELINE]["price"][horizon]["mean_open_to_close"]
        challenger = groups[CHALLENGER]["price"][horizon]["mean_open_to_close"]
        price_delta[horizon] = (
            challenger - baseline if baseline is not None and challenger is not None else None
        )
    result = {
        "groups": groups,
        "challenger_minus_baseline": {
            "price": price_delta,
            "touch": {h: _touch_delta(set(keys[CHALLENGER]), set(keys[BASELINE]), labels, h)
                      for h in TOUCH_HORIZONS},
        },
    }
    if require_postclose_lineage:
        result["one_lot_budget"] = one_lot_budget_report(keys, forward[0], labels=labels)
        _add_touch_paths(groups, {
            (s, limit): _touch_path(
                forward, prices.get(s, {}), actions.get(s, set()), limit, unverified.get(s, set()),
            )
            for s, limit in union
        })
        result["label_evidence"] = {
            "policy": "selected_postclose_raw_v1",
            "checked_stock_days": len(symbols) * len(forward),
            "verified_stock_days": sum(len(days) for days in prices.values()),
            "unverified_stock_days": sum(len(days) for days in unverified.values()),
        }
    return result


def compare_window(
    db: duckdb.DuckDBPyConnection, execution: date, observed_at: datetime,
    *, require_postclose_lineage: bool = False, include_affordable_seats: bool = False,
) -> dict:
    deadline = datetime.combine(execution, time(9, 15), SHANGHAI)
    if observed_at.utcoffset() is None or observed_at < deadline:
        raise ValueError("historical comparison requires an aware observation after the cutoff")
    cutoff = deadline - timedelta(microseconds=1)
    frozen = freeze_pair(db, execution, cutoff, include_affordable_seats=include_affordable_seats)
    forward = _future_sessions(db, execution)
    report = {
        "signal_date": frozen.sessions[-1], "execution_date": execution,
        "input_cutoff": cutoff, "input_sessions": frozen.sessions, "reference_sessions": forward,
        "shared_pool": frozen.shared_pool, "shared_price_sha256": frozen.shared_price_sha256,
        "status": "insufficient_shared_pool", "groups": {}, "challenger_minus_baseline": {},
    }
    if frozen.candidates:
        keys = {n: tuple((s.symbol, s.technical_limit) for s in candidates)
                for n, candidates in frozen.candidates.items()}
        report.update(evaluate_frozen_groups(
            db, keys, forward, observed_at,
            require_postclose_lineage=require_postclose_lineage or include_affordable_seats,
        ))
        report["status"] = "historical_diagnostic"
    if frozen.affordable_candidates:
        ranked = frozen.affordable_candidates
        comparison = {
            "status": "insufficient_affordable_seats",
            "planned_seats_per_group": PICKS,
            "ranked_seats": {
                lookback: [
                    {"original_rank": rank, "symbol": signal.symbol,
                     "technical_limit": signal.technical_limit}
                    for rank, signal in seats
                ]
                for lookback, seats in ranked.items()
            },
        }
        if all(len(seats) == PICKS for seats in ranked.values()):
            keys = {n: tuple((s.symbol, s.technical_limit) for _, s in seats)
                    for n, seats in ranked.items()}
            comparison.update(evaluate_frozen_groups(
                db, keys, forward, observed_at, require_postclose_lineage=True,
            ))
            comparison["status"] = "historical_diagnostic"
        report["affordable_selection"] = comparison
    return report


def audit(
    db: duckdb.DuckDBPyConnection, observed_at: datetime,
    *, require_postclose_lineage: bool = False, include_affordable_seats: bool = False,
) -> dict:
    reports = [
        compare_window(db, day, observed_at, require_postclose_lineage=require_postclose_lineage,
                       include_affordable_seats=include_affordable_seats)
        for day in EXECUTION_DAYS
    ]
    left, right = (set(report["reference_sessions"]) for report in reports)
    return {
        "status": "historical_diagnostic", "observed_at": observed_at,
        "scheduled_pairs": len(EXECUTION_DAYS),
        "complete_price_pairs": {
            h: sum(report["challenger_minus_baseline"].get("price", {}).get(h) is not None
                   for report in reports)
            for h in HORIZONS
        },
        "shared_reference_sessions": sorted(left & right),
        "independent_out_of_sample_pairs": 0,
        "execution_eligible": False, "cash": INITIAL_CASH, "approved_shares": 0,
        "orders": [], "fills": [], "holdings": [],
        "pairs": reports,
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=settings.metadata_db_path)
    parser.add_argument("--touch-paths", action="store_true",
                        help="add first-touch diagnostics with selected post-close raw evidence")
    parser.add_argument("--affordable-seats", action="store_true",
                        help="compare the first four affordable ranks with the original top four")
    args = parser.parse_args(argv)
    options = {"threads": 2, "memory_limit": "1200MB", "temp_directory": ""}
    with duckdb.connect(args.database, read_only=True, config=options) as db:
        db.execute("SET TimeZone='UTC'")
        db.execute("BEGIN TRANSACTION")
        report = audit(db, datetime.now(SHANGHAI), require_postclose_lineage=args.touch_paths,
                       include_affordable_seats=args.affordable_seats)
    print(json.dumps(report, indent=2, default=str, ensure_ascii=False))


if __name__ == "__main__":
    main()
