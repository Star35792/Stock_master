"""Check live warmup coverage and correlate timing gaps with automatic sync records."""

import argparse
import json
from collections import Counter
from datetime import UTC, date, datetime, time
from pathlib import Path

import duckdb

from app.config.settings import settings
from scripts.research.audit_stock_signal_input_timing import _daily_timing
from scripts.research.audit_stock_signal_lookback import (
    EXECUTION_DAY,
    ORIGINAL_FREEZE,
    SHORT_SESSIONS,
)
from scripts.research.freeze_stock_condition_candidates import LOOKBACK, SHANGHAI, _sessions
from scripts.research.observe_stock_signal_lookback_pair import FIRST_TARGET, _open_read, _slots

_JOB_FIELDS = """
    id, status, started_at, finished_at, metadata->>'end_date',
    metadata->'coverage'->>'trade_date'
"""


def _sync_summary(row: tuple | None, cutoff: datetime) -> dict | None:
    if row is None:
        return None
    identifier, status, started, finished, watermark, coverage_date = row
    terminal = status in {"success", "partial", "failed"}
    completed = terminal and finished is not None and started <= finished < cutoff
    return {
        "job_id": identifier,
        "started_at": started,
        "finished_at": finished if completed else None,
        "status": status if completed else "no_terminal_record_before_cutoff",
        "watermark": watermark if completed else None,
        "coverage_date": coverage_date if completed else None,
    }


def _latest_sync(
    db: duckdb.DuckDBPyConnection, cutoff: datetime, *, started_after: datetime | None = None,
    successful_only: bool = False,
) -> dict | None:
    params = {"cutoff": cutoff, "started_after": started_after, "successful_only": successful_only}
    row = db.execute(f"""
        SELECT {_JOB_FIELDS}
        FROM metadata.job_log
        WHERE job_name='auto_data_sync' AND started_at<$cutoff AND created_at<$cutoff
          AND (CAST($started_after AS TIMESTAMPTZ) IS NULL OR started_at>=$started_after)
          AND (NOT $successful_only
               OR (status='success' AND started_at<=finished_at AND finished_at<$cutoff))
        ORDER BY started_at DESC, id DESC
        LIMIT 1
    """, params).fetchone()
    return _sync_summary(row, cutoff)


def _audit_day(
    db: duckdb.DuckDBPyConnection, signal: date, execution: date | None, observed_at: datetime,
) -> dict:
    completed_close = datetime.combine(signal, time(15, 30), SHANGHAI)
    deadline = datetime.combine(execution, time(9, 15), SHANGHAI) if execution else None
    row = {
        "signal_date": signal,
        "execution_date": execution,
        "deadline": deadline,
        "status": "awaiting_signal_close" if deadline else "awaiting_next_open_calendar",
        "status_at": min(deadline, observed_at) if deadline else observed_at,
        "daily_input_evidence": None,
        "latest_sync_attempt": None,
        "latest_successful_sync": None,
    }
    if execution is None or observed_at <= completed_close:
        return row
    timing = _daily_timing(db, signal, execution, observed_at)
    if timing["market_selected_ordered_and_batch_completed"]:
        state = "some_ordered_selected_inputs"
    elif timing["raw_batch_completed"]:
        state = "awaiting_ordered_market"
    elif timing["raw_recorded"]:
        state = "awaiting_raw_batch_completion"
    else:
        state = "awaiting_postclose_raw"
    if observed_at >= deadline and state.startswith("awaiting_"):
        state = f"cutoff_no_{state.removeprefix('awaiting_')}"
    row.update(
        status=state, daily_input_evidence=timing,
        latest_sync_attempt=_latest_sync(db, row["status_at"], started_after=completed_close),
        latest_successful_sync=_latest_sync(db, row["status_at"], successful_only=True),
    )
    return row


def audit(
    db: duckdb.DuckDBPyConnection, observed_at: datetime, *, replay_november: bool = False,
) -> dict:
    if observed_at.utcoffset() is None:
        raise ValueError("an aware observation time is required")
    if replay_november:
        if observed_at < ORIGINAL_FREEZE:
            raise ValueError("November replay requires an observation after the original freeze")
        assessed_at = ORIGINAL_FREEZE
        target = EXECUTION_DAY
        next_open = target
        dates = _sessions(db, target, assessed_at)[-SHORT_SESSIONS:]
        planned = SHORT_SESSIONS
    else:
        assessed_at = observed_at
        target = FIRST_TARGET
        first = _slots(db)[0]
        dates, next_open = first.inputs, first.execution
        planned = LOOKBACK
    reports = [_audit_day(db, day, execution, assessed_at)
               for day, execution in zip(
                   dates, (*dates[1:], next_open) if dates else (), strict=True,
               )]
    return {
        "mode": "november_replay" if replay_november else "forward_warmup",
        "assessed_at": assessed_at,
        "last_auto_data_sync_observed": _latest_sync(db, assessed_at),
        "last_successful_auto_data_sync": _latest_sync(db, assessed_at, successful_only=True),
        "first_target": target,
        "planned_input_sessions": planned,
        "calendar_input_dates": len(dates),
        "signal_closes_assessed": sum(row["daily_input_evidence"] is not None for row in reports),
        "sessions_with_some_ordered_selected_inputs": sum(
            row["status"] == "some_ordered_selected_inputs" for row in reports
        ),
        "session_status_counts": dict(Counter(row["status"] for row in reports)),
        "rows": reports,
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=settings.metadata_db_path)
    parser.add_argument("--replay-november", action="store_true")
    args = parser.parse_args(argv)
    path = Path(args.database).resolve(strict=True)
    with _open_read(path) as db:
        result = audit(db, datetime.now(UTC), replay_november=args.replay_november)
    print(json.dumps(result, default=str, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
