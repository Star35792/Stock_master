from datetime import date
from decimal import Decimal

import duckdb
import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

from app.database import session
from app.models.system import JobLog
from app.repositories.research_read import _BAR_COLUMNS, WarmResearchReadRepository
from scripts.maintenance.backfill_price_limits import _run

DAY = date(2026, 9, 23)


def test_backfill_and_replay_require_matching_raw_evidence(tmp_path, monkeypatch):
    path = tmp_path / "limits.duckdb"
    engine = create_engine(f"duckdb:///{path.as_posix()}")
    session.initialize_database(engine)
    session_factory = sessionmaker(engine)
    monkeypatch.setattr(session, "SessionLocal", session_factory)
    with engine.begin() as db:
        db.execute(text("""
            INSERT INTO raw.daily_bar
                (id, batch_id, source_name, source_type, source_priority, symbol, trade_date,
                 security_type, adjust_type, open, high, low, close, volume, amount,
                 limit_up, limit_down, special_treatment_status, is_suspended)
            SELECT n, 1, 'fixture', 'api', 1,
                CASE WHEN n=3 THEN '600099.SH' ELSE '60000' || n || '.SH' END,
                CASE WHEN n=4 THEN DATE '2026-09-22' ELSE DATE '2026-09-23' END,
                'stock', 'none', 10, 10.20, 9.80, 10, 10000, 100000,
                CASE WHEN n<>2 THEN 11 END,
                CASE WHEN n=6 THEN 9.90 WHEN n<>2 THEN 9 END,
                CASE WHEN n=7 THEN 'ST' ELSE 'normal' END, n=9
            FROM range(1,10) keys(n)
        """))
        db.execute(text("""
            INSERT INTO market.daily_bar
                (id, selected_raw_id, symbol, trade_date, security_type, adjust_type,
                 open, high, low, close, volume, amount, limit_up, limit_down,
                 special_treatment_status, is_suspended, quality_status, is_suspect, source_name,
                 created_at, updated_at)
            SELECT n, n, '60000' || n || '.SH', DATE '2026-09-23', 'stock', 'none',
                10, CASE WHEN n=8 THEN 10.10 ELSE 10.20 END, 9.80, 10, 10000, 100000,
                CASE WHEN n=5 THEN 10.50 WHEN n IN (7,9) THEN 11 END,
                CASE WHEN n IN (1,7,9) THEN 9 END,
                'normal', false, 'trusted', false, 'fixture',
                TIMESTAMPTZ '2026-09-23 16:00:00+08:00', TIMESTAMPTZ '2026-09-23 16:00:00+08:00'
            FROM range(1,10) keys(n)
        """))
    engine.dispose()
    with duckdb.connect(str(path), read_only=True) as db:
        repo = WarmResearchReadRepository(db)
        keys = {"start_date": DAY, "end_date": DAY,
                "symbols": [f"60000{n}.SH" for n in range(1, 10)]}
        assert repo.reported_execution_keys(**keys) == set()
    assert _run(1) == 0
    assert _run(1) == 0
    with engine.connect() as db:
        assert db.execute(text("""
            SELECT id, limit_up, limit_down FROM market.daily_bar ORDER BY id
        """)).all() == [
            (1, Decimal("11"), Decimal("9")),
            (2, None, None),
            (3, None, None),
            (4, None, None),
            (5, Decimal("10.50"), None),
            (6, None, None),
            (7, Decimal("11"), Decimal("9")),
            (8, None, None),
            (9, Decimal("11"), Decimal("9")),
        ]
        assert db.execute(
            select(JobLog.status, JobLog.rows_read, JobLog.rows_updated)
            .where(JobLog.job_name == "restore_reported_price_limits")
        ).all() == [("success", 7, 1)]
        assert db.execute(text("""
            SELECT id FROM market.daily_bar WHERE updated_at > created_at ORDER BY id
        """)).scalars().all() == [1]
    engine.dispose()
    with duckdb.connect(str(path), read_only=True) as db:
        repo = WarmResearchReadRepository(db)
        assert repo.reported_execution_keys(**keys) == {("600001.SH", DAY)}


@pytest.mark.parametrize(
    ("status", "enrich", "stored", "expected"),
    [
        ("ST", True, (None, None), (Decimal("11"), Decimal("9"))),
        (None, True, (None, None), (Decimal("11"), Decimal("9"))),
        ("unknown", True, (None, None), (Decimal("11"), Decimal("9"))),
        ("normal", True, (None, Decimal("9")), (Decimal("11"), Decimal("9"))),
        ("normal", False, (None, Decimal("9")), (None, Decimal("9"))),
    ],
)
def test_warm_read_preserves_scenario_default_and_explicit_strict_opt_out(
    status, enrich, stored, expected,
):
    values = {
        "symbol": "600001.SH", "trade_date": DAY, "security_type": "stock",
        "adjust_type": "none", "pre_close": Decimal("10"),
        "special_treatment_status": status, "limit_up": stored[0], "limit_down": stored[1],
    }
    record = tuple(values.get(column) for column in _BAR_COLUMNS)
    row = WarmResearchReadRepository._to_bar(record, enrich_price_limits=enrich)
    assert (row.limit_up, row.limit_down) == expected
