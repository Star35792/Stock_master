from datetime import date, datetime, timedelta

import duckdb
import pytest

from scripts.research import audit_stock_signal_warmup as warmup
from scripts.research.observe_stock_signal_lookback_pair import Slot

SIGNAL = date(2026, 11, 30)
EXECUTION = date(2026, 12, 1)
DEADLINE = datetime(2026, 12, 1, 9, 15, tzinfo=warmup.SHANGHAI)


@pytest.fixture
def jobs():
    with duckdb.connect(":memory:") as db:
        db.execute("""
            CREATE SCHEMA metadata;
            CREATE TABLE metadata.job_log (
                id BIGINT, job_name VARCHAR, status VARCHAR, started_at TIMESTAMPTZ,
                created_at TIMESTAMPTZ, finished_at TIMESTAMPTZ, metadata JSON
            );
        """)
        yield db


def test_attempt_and_success_are_separate_and_hide_late_terminal_metadata(jobs):
    for identifier, started, created, finished in (
        (1, DEADLINE - timedelta(hours=16), DEADLINE - timedelta(hours=16),
         DEADLINE - timedelta(hours=15)),
        (2, DEADLINE - timedelta(minutes=15), DEADLINE - timedelta(minutes=15), DEADLINE),
        (3, DEADLINE, DEADLINE, DEADLINE + timedelta(minutes=1)),
        (4, DEADLINE - timedelta(minutes=1), DEADLINE, DEADLINE + timedelta(minutes=2)),
    ):
        jobs.execute("""
            INSERT INTO metadata.job_log VALUES
            (?, 'auto_data_sync', 'success', ?, ?, ?,
             '{"end_date":"2026-11-30","coverage":{"trade_date":"2026-11-27"}}')
        """, [identifier, started, created, finished])

    attempt = warmup._latest_sync(jobs, DEADLINE)
    success = warmup._latest_sync(jobs, DEADLINE, successful_only=True)
    assert attempt["job_id"] == 2
    assert attempt["status"] == "no_terminal_record_before_cutoff"
    assert attempt["finished_at"] is attempt["watermark"] is attempt["coverage_date"] is None
    assert success["job_id"] == 1
    assert success["watermark"] == "2026-11-30"
    assert success["coverage_date"] == "2026-11-27"


@pytest.mark.parametrize(("levels", "stage"), [
    ((0, 0, 0), "postclose_raw"),
    ((3, 0, 0), "raw_batch_completion"),
    ((3, 2, 0), "ordered_market"),
])
def test_incomplete_stage_changes_when_deadline_arrives(jobs, monkeypatch, levels, stage):
    raw, completed, ready = levels
    monkeypatch.setattr(warmup, "_daily_timing", lambda *args: {
        "raw_recorded": raw, "raw_batch_completed": completed,
        "market_selected_ordered_and_batch_completed": ready,
    })
    before = warmup._audit_day(jobs, SIGNAL, EXECUTION, DEADLINE - timedelta(seconds=1))
    assert before["status"] == f"awaiting_{stage}"
    at = warmup._audit_day(jobs, SIGNAL, EXECUTION, DEADLINE)
    assert at["status"] == f"cutoff_no_{stage}"
    assert at["latest_sync_attempt"] is None
    assert at["latest_successful_sync"] is None


def test_published_counts_remain_some_and_calendar_does_not_infer_next_open(jobs, monkeypatch):
    monkeypatch.setattr(warmup, "_daily_timing", lambda *args: {
        "raw_recorded": 5, "raw_batch_completed": 4,
        "market_selected_ordered_and_batch_completed": 1,
    })
    monkeypatch.setattr(warmup, "_slots", lambda *args: (Slot(1, (SIGNAL, EXECUTION), ()),))
    report = warmup.audit(jobs, DEADLINE)
    assert report["planned_input_sessions"] == 21
    assert report["calendar_input_dates"] == 2
    assert report["session_status_counts"] == {
        "some_ordered_selected_inputs": 1, "awaiting_next_open_calendar": 1,
    }
    assert report["rows"][1]["deadline"] is None
    assert report["rows"][1]["daily_input_evidence"] is None
