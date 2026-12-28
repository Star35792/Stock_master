import hashlib
import json
from datetime import UTC, date, datetime
from decimal import Decimal as D
from types import SimpleNamespace as Row

import duckdb
import pytest

from scripts.research import audit_main_board_fills as evidence

S = "600001.SH"
A, B, C = date(2025, 2, 10), date(2025, 2, 11), date(2025, 2, 12)
CUTOFF = datetime(2026, 1, 1, tzinfo=UTC)


def fake_raw(con, *, duplicate=False, tamper=False):
    request = evidence.audit.proof.Request(S, A, B, "d")
    fields = request.fields.split(",")
    rows = [
        [str(day), request.vendor_code, "10", "10", "10", "10", "10", "2000", "20000",
         "3", "1", "0"] for day in ([A, A] if duplicate else [A, B])
    ]
    payload = dict(fields=fields, rows=rows, request=request.parameters(), error_code="0")
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    sha = hashlib.sha256(raw.encode()).hexdigest()
    params = dict(
        **request.parameters(), research_scope="raw_only", pit_verified=False,
        observed_at_utc="2025-02-12T00:00:00+00:00", response_sha256=sha,
    )
    con.execute("""
        CREATE SCHEMA raw;
        CREATE TABLE raw.vendor_snapshot(
            id INT,batch_id INT,raw_payload JSON,row_hash VARCHAR,source_name VARCHAR,
            dataset VARCHAR,snapshot_date DATE
        );
        CREATE TABLE raw.import_batch(
            id INT,source_name VARCHAR,dataset VARCHAR,request_params JSON,row_count INT,
            accepted_count INT,rejected_count INT,source_type VARCHAR,status VARCHAR,
            finished_at TIMESTAMPTZ
        );
    """)
    con.execute("""
        INSERT INTO raw.vendor_snapshot VALUES (1,2,?,?, 'baostock','stock_execution_evidence',?)
    """, [raw, "bad" if tamper else sha, B])
    con.execute("""
        INSERT INTO raw.import_batch VALUES
        (2,'baostock','stock_execution_evidence',?,2,2,0,'api','success','2025-02-12 01:00:00+00')
    """, [json.dumps(params)])
    return {day: dict(zip(fields, row, strict=True)) for day, row in zip((A, B), rows, strict=True)}


def test_interval_only_reuses_the_requested_keys_and_cutoff():
    with duckdb.connect() as con:
        rows = fake_raw(con)
        received, batches = evidence.intervals(con, {(S, A), (S, C)}, CUTOFF)
        assert received == {(S, A): rows[A]}
        assert len(batches) == 1 and batches[0]["hits"] == 1
        earlier = datetime(2025, 2, 12, 1, tzinfo=UTC)
        assert evidence.intervals(con, {(S, A)}, earlier) == ({}, [])


@pytest.mark.parametrize("bad", ["tamper", "duplicate"])
def test_duplicate_dates_and_receipt_hash_changes_fail_closed(bad):
    with duckdb.connect() as con:
        fake_raw(con, **{bad: True})
        with pytest.raises(ValueError, match="hash|ambiguous"):
            evidence.intervals(con, {(S, B)}, CUTOFF)


def test_reconcile_distinguishes_missing_from_mismatch_and_counts_repeated_execution():
    with duckdb.connect() as con:
        rows = fake_raw(con)
    quotes = {
        (S, day): Row(
            symbol=S, trade_date=day, source_name="independent", adjust_type="none",
            quality_status="trusted", is_suspended=False, is_suspect=False, selected_raw_id=7,
            open=D(10), high=D(10), low=D(10), close=D(10), volume=D(2000), amount=D(20000),
        )
        for day in (A, B, C)
    }
    entries = {(S, B): 2, (S, C): 1}
    result = evidence.reconcile(
        [A, B, C], Row(quotes=quotes), {(S, B): {**rows[B], "amount": "19999"}},
        (entries, 2, 4), gaps=True,
    )
    assert result["counts"] == {"amount": 1} and result["missing"] == 1
    assert result["weighted"] == {"amount": 2, "missing": 1}
    assert result["gaps"] == [(S, C)] and result["inferred"] == 3
    assert result["turnover_differences"][0]["amount_delta"] == -1


def test_aware_cutoff_required_before_any_database_access():
    with pytest.raises(ValueError, match="aware"):
        evidence.run(datetime(2026, 1, 1))
