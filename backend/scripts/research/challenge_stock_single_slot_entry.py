"""Compare historical first-price events under a single daily entry slot."""

from __future__ import annotations

import argparse
import json
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

import duckdb

from app.config.settings import settings
from scripts.research.challenge_conditional_fill_paths import INITIAL_CASH
from scripts.research.challenge_stock_factor_increment import (
    EXECUTION_DAYS,
    _future_sessions,
    _label_inputs,
)
from scripts.research.challenge_stock_signal_lookback_pair import (
    _affordable_seats,
    _missing_price_reason,
    freeze_pair,
)
from scripts.research.freeze_stock_condition_candidates import SHANGHAI

SLOT_TENURES = (1, 2, 3)
BUDGET_WITHIN_TOP_FOUR = "budget_within_top_four"
type RankedSeats = tuple[tuple[int, str, Decimal], ...]


def trace_slot(
    seats: RankedSeats,
    sessions: tuple[date, ...],
    prices: dict,
    actions: dict,
    unverified: dict,
    *,
    active_sessions: int,
    allow_equal: bool,
) -> dict:
    """Assign a seat before checking its daily bar and stop at its first event or unknown."""
    path = []
    for index, day in enumerate(sessions):
        seat_index = index // active_sessions
        step = {"trade_date": day, "status": "unassigned"}
        path.append(step)
        if seat_index >= len(seats):
            continue

        rank, symbol, limit = seats[seat_index]
        step.update(seat=seat_index + 1, original_rank=rank, symbol=symbol, technical_limit=limit)
        daily = prices.get(symbol, {})
        if actions.get(symbol, set()).intersection(sessions[:index + 1]):
            reason = "corporate_action"
        else:
            reason = _missing_price_reason((day,), daily, set(), unverified.get(symbol, set()))
        if reason is not None:
            step.update(status="unknown", missing_reason=reason)
            return {"status": "unknown", "path": path}

        opening, low, _ = daily[day]
        crossed = low < limit or (allow_equal and low == limit)
        step.update(status="price_touch" if crossed else "no_touch", open=opening, daily_low=low)
        if crossed:
            return {"status": "price_touch", "path": path}
    return {"status": "no_touch", "path": path}


def slot_labels_ready(sessions: tuple[date, ...], observed_at: datetime) -> bool:
    return (len(sessions) == SLOT_TENURES[-1] and observed_at.utcoffset() is not None
            and observed_at > datetime.combine(sessions[-1], time(15, 30), SHANGHAI))


def evaluate_slot_paths(
    db: duckdb.DuckDBPyConnection,
    groups: dict[int, dict[str, RankedSeats]],
    sessions: tuple[date, ...],
    observed_at: datetime,
) -> dict:
    if not slot_labels_ready(sessions, observed_at):
        raise ValueError("comparison requires an aware observation after three reference sessions")
    symbols = tuple(sorted({symbol for group in groups.values() for seats in group.values()
                            for _, symbol, _ in seats}))
    prices, actions, unverified = _label_inputs(
        db, symbols, sessions, observed_at, require_postclose_lineage=True,
    )
    group_reports = {}
    for lookback, group in groups.items():
        group_reports[lookback] = {}
        for policy, seats in group.items():
            group_reports[lookback][policy] = {
                "candidates": [
                    {"original_rank": rank, "symbol": symbol, "technical_limit": limit}
                    for rank, symbol, limit in seats
                ],
                "active_sessions": {
                    tenure: {
                        mode: trace_slot(seats, sessions, prices, actions, unverified,
                                         active_sessions=tenure, allow_equal=allow_equal)
                        for mode, allow_equal in (("strict", False), ("inclusive", True))
                    }
                    for tenure in SLOT_TENURES
                },
            }
    return {
        "groups": group_reports,
        "label_evidence": {
            "policy": "selected_postclose_raw_v1",
            "checked_stock_days": len(symbols) * len(sessions),
            "verified_stock_days": sum(len(days) for days in prices.values()),
            "unverified_stock_days": sum(len(days) for days in unverified.values()),
        },
    }


def compare_window(db: duckdb.DuckDBPyConnection, target: date, observed_at: datetime) -> dict:
    cutoff = datetime.combine(target, time(9, 15), SHANGHAI) - timedelta(microseconds=1)
    sessions = _future_sessions(db, target)[:SLOT_TENURES[-1]]
    if not slot_labels_ready(sessions, observed_at):
        raise ValueError("comparison requires an aware observation after the reference sessions")
    frozen = freeze_pair(db, target, cutoff, include_affordable_seats=True)
    report = {
        "target": target, "input_cutoff": cutoff, "reference_sessions": sessions,
        "shared_pool": frozen.shared_pool, "shared_price_sha256": frozen.shared_price_sha256,
        "status": "insufficient_shared_pool", "groups": {},
    }
    if frozen.affordable_candidates:
        groups = {
            lookback: {
                policy: tuple(
                    (rank, signal.symbol, signal.technical_limit) for rank, signal in seats
                )
                for policy, seats in (
                    (BUDGET_WITHIN_TOP_FOUR, _affordable_seats(list(candidates), target)),
                    ("first_four_affordable", frozen.affordable_candidates[lookback]),
                )
            }
            for lookback, candidates in frozen.candidates.items()
        }
        report.update(status="historical_diagnostic", **evaluate_slot_paths(
            db, groups, sessions, observed_at,
        ))
    return report


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=settings.metadata_db_path)
    args = parser.parse_args(argv)
    options = {"threads": 2, "memory_limit": "1200MB", "temp_directory": ""}
    with duckdb.connect(args.database, read_only=True, config=options) as db:
        db.execute("SET TimeZone='UTC'")
        db.execute("BEGIN TRANSACTION")
        observed_at = datetime.now(SHANGHAI)
        report = {
            "observed_at": observed_at,
            "independent_out_of_sample_pairs": 0,
            "execution_eligible": False,
            "cash": INITIAL_CASH,
            "approved_shares": 0,
            "orders": [],
            "fills": [],
            "holdings": [],
            "pairs": [compare_window(db, day, observed_at) for day in EXECUTION_DAYS],
        }
    print(json.dumps(report, default=str, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
