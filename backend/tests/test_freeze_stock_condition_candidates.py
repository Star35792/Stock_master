from datetime import date, datetime, time, timedelta
from decimal import Decimal as D

import duckdb
import pytest

from scripts.research.freeze_stock_condition_candidates import SHANGHAI, freeze

EXECUTION = date(2026, 11, 30)
REVIEW = date(2026, 11, 27)
AS_OF = datetime(2026, 11, 28, 10, tzinfo=SHANGHAI)


@pytest.fixture
def market():
    with duckdb.connect(":memory:") as db:
        db.execute("""
            CREATE SCHEMA market;
            CREATE SCHEMA raw;
            CREATE TABLE market.trading_calendar AS
            SELECT exchange, day::DATE AS trade_date, true AS is_open
            FROM (VALUES ('SH'), ('SZ')) e(exchange),
                 generate_series(DATE '2026-11-07', DATE '2026-11-27', INTERVAL 1 DAY) d(day)
            UNION ALL SELECT exchange, DATE '2026-11-30', true
            FROM (VALUES ('SH'), ('SZ')) x(exchange);
            CREATE TABLE raw.daily_bar AS
            SELECT 100*n + date_diff('day', DATE '2026-11-07', trade_date) AS id,
                   '60000' || n || '.SH' AS symbol, trade_date, 'stock' AS security_type,
                   'none' AS adjust_type, 'fixture' AS source_name, x.price AS open,
                   x.price AS close,
                   x.price + 0.05 AS high, x.price - 0.05 AS low,
                   10000000::DECIMAL(24,4) AS volume, 60000000::DECIMAL(24,4) AS amount,
                   timezone('Asia/Shanghai', trade_date::TIMESTAMP + interval '16:10')
                       AS imported_at
            FROM market.trading_calendar, range(1,5) r(n)
            CROSS JOIN LATERAL (
                SELECT (8 + (3-n) * (trade_date-DATE '2026-11-07') * 0.01)::DECIMAL(18,4) AS price
            ) x
            WHERE exchange='SH' AND trade_date<=DATE '2026-11-27';
            CREATE TABLE market.daily_bar AS
            SELECT *, id AS selected_raw_id, imported_at + interval 10 minutes AS created_at,
                imported_at + interval 10 minutes AS updated_at, 'trusted' AS quality_status,
                false AS is_suspect, false AS is_suspended
            FROM raw.daily_bar;
            CREATE TABLE market.corporate_action (
                symbol VARCHAR, ex_date DATE, created_at TIMESTAMPTZ, updated_at TIMESTAMPTZ
            );
            CREATE TABLE market.valuation_snapshot (
                id BIGINT, symbol VARCHAR, trade_date DATE, source_name VARCHAR,
                close DECIMAL(18,4), pe_ttm DECIMAL(18,4), pb DECIMAL(18,4), currency VARCHAR,
                created_at TIMESTAMPTZ, updated_at TIMESTAMPTZ, raw_payload JSON
            );
        """)
        yield db


def test_freeze_excludes_unseen_rows_and_future_sessions(market) -> None:
    market.execute("""
        UPDATE raw.daily_bar SET imported_at = TIMESTAMPTZ '2026-11-28 10:01:00+08'
        WHERE symbol='600003.SH' AND trade_date='2026-11-27'
    """)
    market.execute("""
        UPDATE raw.daily_bar SET imported_at = imported_at + interval 15 minutes
        WHERE symbol='600002.SH' AND trade_date='2026-11-27'
    """)
    market.execute("""
        INSERT INTO market.corporate_action VALUES
        ('600004.SH','2026-11-27','2026-11-27 16:00:00+08','2026-11-27 16:00:00+08'),
        ('600002.SH','2026-11-27','2026-11-28 10:01:00+08','2026-11-28 10:01:00+08')
    """)
    before = freeze(market, EXECUTION, AS_OF)
    assert before["complete_price_sources"] == 3
    assert before["complete_with_chronological_selected_raw"] == 2
    assert before["selected_raw_first_seen_after_market_update"] == 1
    assert before["excluded_known_corporate_action"] == 1
    assert {r["symbol"] for r in before["candidates"]} == {"600001.SH", "600002.SH"}
    assert all(r["approved_shares"] == 0 for r in before["candidates"])
    assert before["orders"] == before["holdings"] == []

    market.execute("""
        INSERT INTO market.daily_bar
        SELECT * REPLACE (DATE '2026-11-30' AS trade_date, 1000 AS close)
        FROM market.daily_bar WHERE trade_date='2026-11-27'
    """)
    market.execute("""
        INSERT INTO raw.daily_bar
        SELECT * REPLACE (DATE '2026-11-30' AS trade_date, 1000 AS close)
        FROM raw.daily_bar WHERE trade_date='2026-11-27'
    """)
    assert freeze(market, EXECUTION, AS_OF) == before


def test_valuation_uses_only_matching_nonisolated_versions_seen_before_freeze(market) -> None:
    market.execute("""
        INSERT INTO market.valuation_snapshot VALUES
        (1,'600001.SH','2026-11-27','fixture_a',8.40,20,2,'CNY',
          '2026-11-27 17:00:00+08','2026-11-27 17:00:00+08',NULL),
        (2,'600001.SH','2026-11-27','fixture_b',8.40,30,2,'CNY',
          '2026-11-27 17:00:00+08','2026-11-27 17:00:00+08',NULL),
        (3,'600001.SH','2026-11-27','future',8.40,1,1,'CNY',
          '2026-11-28 10:01:00+08','2026-11-28 10:01:00+08',NULL),
        (4,'600001.SH','2026-11-27','wrong_close',8.41,1,1,'CNY',
          '2026-11-27 17:00:00+08','2026-11-27 17:00:00+08',NULL),
        (5,'600001.SH','2026-11-27','isolated',8.40,40,4,'CNY',
          '2026-11-27 17:00:00+08','2026-11-27 17:00:00+08','{"_research_batch_id":99}')
    """)
    candidates = freeze(market, EXECUTION, AS_OF)["candidates"]
    row = next(row for row in candidates if row["symbol"] == "600001.SH")
    assert [value["id"] for value in row["valuation_inputs"]] == [1, 2]
    assert row["technical_limit"] == D("8.31")
    assert row["scenario_limit"] == D("4.20")
    assert row["stress_shares"] > 0
    assert row["reserve_at_stress_size"] <= D(5000)
    assert row["approved_shares"] == 0


def test_freeze_refuses_at_the_auction_cutoff(market) -> None:
    with pytest.raises(ValueError, match="between"):
        freeze(market, EXECUTION, datetime.combine(EXECUTION, time(9, 15), SHANGHAI))
    with pytest.raises(ValueError, match="aware"):
        freeze(market, EXECUTION, datetime.combine(REVIEW + timedelta(days=1), time(10)))
