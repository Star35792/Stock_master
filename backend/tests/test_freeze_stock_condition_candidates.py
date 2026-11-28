from datetime import date, datetime, time, timedelta
from decimal import Decimal as D

import duckdb
import pytest

from scripts.research.audit_stock_signal_input_timing import audit as audit_input_timing
from scripts.research.audit_stock_signal_lookback import ORIGINAL_FREEZE, _price_history, _window
from scripts.research.challenge_stock_signal_lookback_pair import freeze_pair
from scripts.research.compare_stock_condition_eligibility import compare
from scripts.research.freeze_stock_condition_candidates import SHANGHAI, _sessions, freeze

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


def test_short_window_distinguishes_freeze_and_each_prior_auction(market) -> None:
    market.execute("""
        UPDATE raw.daily_bar SET source_name = 'different'
        WHERE symbol='600001.SH' AND trade_date='2026-11-07';
        UPDATE market.daily_bar SET updated_at = TIMESTAMPTZ '2026-11-22 09:15:00+08'
        WHERE symbol='600002.SH' AND trade_date='2026-11-21';
        UPDATE raw.daily_bar SET imported_at = TIMESTAMPTZ '2026-11-28 10:00:00+08'
        WHERE symbol='600003.SH' AND trade_date='2026-11-27';
        UPDATE market.daily_bar SET created_at = updated_at + interval 1 minute
        WHERE symbol='600004.SH' AND trade_date='2026-11-21';
    """)
    sessions = _sessions(market, EXECUTION, AS_OF)
    prices = _price_history(market, sessions, AS_OF)
    full, _ = _window(market, prices, sessions, AS_OF, EXECUTION)
    short, signals = _window(market, prices, sessions[-11:], AS_OF, EXECUTION)

    assert full["complete"] == short["complete"] == 3
    assert full["ordered_ranked"] == 1
    assert short["ordered_ranked"] == 2
    assert short["complete_at_every_next_open"] == 1
    assert short["late_ordered_rows_by_session"] == {"2026-11-21": 1}
    assert signals["600001.SH"].amount_mean_20 == D(60_000_000)
    assert short["valuation_scenario_passed"] == 0


def test_input_timing_separates_raw_batch_and_selected_market_cutoffs(market) -> None:
    market.execute("""
        ALTER TABLE raw.daily_bar ADD batch_id BIGINT;
        ALTER TABLE raw.daily_bar ADD is_suspended BOOLEAN DEFAULT false;
        UPDATE raw.daily_bar SET batch_id=id;
        UPDATE raw.daily_bar SET imported_at=TIMESTAMPTZ '2026-11-27 09:15:00+08'
        WHERE symbol='600003.SH' AND trade_date='2026-11-26';
        CREATE TABLE raw.import_batch AS
        SELECT id, source_name, 'success' AS status, imported_at AS started_at,
               imported_at AS finished_at FROM raw.daily_bar;
        UPDATE raw.import_batch SET finished_at=TIMESTAMPTZ '2026-11-27 09:15:00+08'
        WHERE id=(SELECT id FROM raw.daily_bar
                  WHERE symbol='600002.SH' AND trade_date='2026-11-26');
        UPDATE raw.import_batch SET source_name='unrelated'
        WHERE id=(SELECT id FROM raw.daily_bar
                  WHERE symbol='600004.SH' AND trade_date='2026-11-26');
        INSERT INTO raw.daily_bar
        SELECT * REPLACE (id+1000 AS id, batch_id+1000 AS batch_id, 'second' AS source_name)
        FROM raw.daily_bar WHERE symbol='600001.SH' AND trade_date='2026-11-26';
        INSERT INTO raw.import_batch
        SELECT id, source_name, 'partial', imported_at, imported_at
        FROM raw.daily_bar WHERE source_name='second';
        UPDATE market.daily_bar SET updated_at=TIMESTAMPTZ '2026-11-27 09:15:00+08'
        WHERE symbol='600001.SH' AND trade_date='2026-11-26';
        UPDATE market.daily_bar SET amount=amount+1
        WHERE symbol='600004.SH' AND trade_date='2026-11-26';
    """)

    reports = audit_input_timing(market)
    assert len(reports) == 11
    before_auction, before_freeze = reports[-2:]
    assert before_auction["input_cutoff"] == datetime(2026, 11, 27, 9, 15, tzinfo=SHANGHAI)
    assert before_auction["raw_recorded"] == 3
    assert before_auction["raw_batch_completed"] == 1
    assert before_auction["batch_completed_by_source"] == {"fixture": 1, "second": 1}
    assert before_auction["market_selected_price_matched"] == 1
    assert before_auction["market_selected_lineage_ordered"] == 1
    assert before_auction["market_selected_ordered_and_batch_completed"] == 0
    assert before_auction["raw_batch_completed_without_matching_ordered_market"] == 1
    assert before_auction["raw_batch_completed_with_late_selected_market"] == 1
    assert before_freeze["input_cutoff"] == ORIGINAL_FREEZE
    assert before_freeze["market_selected_ordered_and_batch_completed"] == 4


def test_paired_selection_requires_both_liquidity_gates_and_full_ordered_lineage(market) -> None:
    market.execute("""
        INSERT INTO raw.daily_bar
        SELECT f.* REPLACE (id+n*1000 AS id, '60000' || n || '.SH' AS symbol,
            CASE
                WHEN n=5 AND trade_date>='2026-11-18' THEN 1000000
                WHEN n=5 THEN 120000000
                WHEN n=6 AND trade_date<'2026-11-18' THEN 1000000
                ELSE amount
            END AS amount)
        FROM raw.daily_bar f, range(5,9) r(n) WHERE symbol='600004.SH';
        INSERT INTO market.daily_bar
        SELECT *, id AS selected_raw_id, imported_at + interval 10 minutes AS created_at,
            imported_at + interval 10 minutes AS updated_at, 'trusted' AS quality_status,
            false AS is_suspect, false AS is_suspended
        FROM raw.daily_bar WHERE symbol IN ('600005.SH','600006.SH','600007.SH','600008.SH');
        UPDATE market.daily_bar SET source_name='other'
        WHERE symbol='600007.SH' AND trade_date='2026-11-08';
        INSERT INTO market.corporate_action VALUES
        ('600008.SH','2026-11-09','2026-11-09 18:00:00+08','2026-11-09 18:00:00+08');
    """)

    frozen = freeze_pair(market, EXECUTION, AS_OF)
    assert frozen.shared_pool == 4
    expected = {"600001.SH", "600002.SH", "600003.SH", "600004.SH"}
    assert {row.symbol for row in frozen.candidates[10]} == expected
    assert {row.symbol for row in frozen.candidates[20]} == expected

    market.execute("""
        UPDATE raw.daily_bar SET imported_at=TIMESTAMPTZ '2026-11-28 10:00:00+08'
        WHERE symbol='600004.SH' AND trade_date='2026-11-27'
    """)
    incomplete = freeze_pair(market, EXECUTION, AS_OF)
    assert incomplete.shared_pool == 3
    assert incomplete.candidates == {}


def test_valuation_first_can_surface_eligible_stocks_outside_the_technical_four(market) -> None:
    market.execute("""
        INSERT INTO raw.daily_bar
        SELECT * REPLACE (id + 500 AS id, '600005.SH' AS symbol)
        FROM raw.daily_bar WHERE symbol='600004.SH';
        INSERT INTO market.daily_bar
        SELECT * REPLACE (id + 500 AS id, selected_raw_id + 500 AS selected_raw_id,
                          '600005.SH' AS symbol)
        FROM market.daily_bar WHERE symbol='600004.SH';
        INSERT INTO market.valuation_snapshot VALUES
        (1,'600005.SH','2026-11-27','source_a',7.80,10,1,'CNY',
          '2026-11-27 17:00:00+08','2026-11-27 17:00:00+08',NULL),
        (2,'600005.SH','2026-11-27','source_b',7.80,10,1.75,'CNY',
          '2026-11-27 17:00:00+08','2026-11-27 17:00:00+08',NULL),
        (3,'600001.SH','2026-11-27','source_a',8.40,20,3,'CNY',
          '2026-11-27 17:00:00+08','2026-11-27 17:00:00+08',NULL),
        (4,'600002.SH','2026-11-27','source_a',8.20,10,1,'CNY',
          '2026-11-27 17:00:00+08','2026-11-27 17:00:00+08','{"_research_batch_id":99}'),
        (5,'600003.SH','2026-11-27','source_a',8.03,10,1,'CNY',
          '2026-11-27 17:00:00+08','2026-11-27 17:00:00+08',NULL),
        (6,'600004.SH','2026-11-27','source_a',7.80,-1,1,'CNY',
          '2026-11-27 17:00:00+08','2026-11-27 17:00:00+08',NULL),
        (7,'600004.SH','2026-11-27','source_b',7.80,10,1,'CNY',
          '2026-11-27 17:00:00+08','2026-11-27 17:00:00+08',NULL);
    """)
    result = compare(market, EXECUTION, AS_OF)
    assert result["chronological_pool"] == 5
    assert len(result["rank_then_screen"]) == 4
    assert result["excluded_by_reason"] == {
        "三日普通价带下不可达": 1, "仅有隔离估值": 1,
        "收盘或币种不匹配": 1, "同价估值存在非正值": 1,
    }
    assert result["screened_pool"] == 1
    [screened] = result["screen_then_rank"]
    assert screened["symbol"] not in result["original_technical_four"]
    assert screened["symbol"] == "600005.SH"
    assert screened["valuation_ids"] == [1, 2]
    assert screened["scenario_limit"] == D("6.68")
    assert screened["earliest_touch"] == 2
    assert screened["stress_shares"] > 0
    assert screened["approved_shares"] == 0
    assert result["cash"] == D("100000")
    assert result["orders"] == result["fills"] == result["holdings"] == []
    assert not result["eligible_for_execution"]


def test_valuation_comparison_excludes_late_values_and_inverted_price_lineage(market) -> None:
    market.execute("""
        INSERT INTO market.valuation_snapshot VALUES
        (1,'600001.SH','2026-11-26','prior',8.38,10,1,'CNY',
          '2026-11-26 17:00:00+08','2026-11-26 17:00:00+08',NULL),
        (2,'600001.SH','2026-11-27','late_update',8.40,10,1,'CNY',
          '2026-11-27 17:00:00+08','2026-11-28 10:00:00+08',NULL),
        (3,'600002.SH','2026-11-27','unproven_bar',8.20,10,1,'CNY',
          '2026-11-27 17:00:00+08','2026-11-27 17:00:00+08',NULL);
        UPDATE raw.daily_bar SET imported_at = imported_at + interval 15 minutes
        WHERE symbol='600002.SH' AND trade_date='2026-11-27';
    """)
    result = compare(market, EXECUTION, AS_OF)
    assert result["technical_pool"] == 4
    assert result["chronological_pool"] == 3
    assert result["excluded_by_reason"] == {"截点无同日估值": 3}
    assert result["screen_then_rank"] == []

    later = compare(market, EXECUTION, AS_OF + timedelta(seconds=1))
    assert [row["symbol"] for row in later["screen_then_rank"]] == ["600001.SH"]
