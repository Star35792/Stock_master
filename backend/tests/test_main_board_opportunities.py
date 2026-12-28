"""In-memory sections, past-only actions and explicit industry histories."""

from contextlib import contextmanager
from datetime import date, timedelta
from decimal import Decimal as D
from statistics import pstdev

import duckdb
import pytest

from scripts.research import (
    freeze_main_board as ranks,
    main_board_eligibility as scope,
    main_board_opportunities as opp,
    replay_dynamic_stock_pool as replay,
)

START = date(2024, 1, 3)


def code(i):
    return f"{i:06d}.SZ"


@contextmanager
def market(count=30, *, start=START, sessions=3):
    days = [start + timedelta(days=i) for i in range(sessions)]
    master = {
        code(i): scope.Listing(
            code(i), code(i)[:6], "SZ", "stock", "CNY", date(2010, 1, 1), None,
        ) for i in range(1, count + 1)
    }
    with duckdb.connect(config={"threads": 1}) as con:
        con.execute("""
            ATTACH ':memory:' AS control;
            CREATE SCHEMA control.market;
            CREATE SCHEMA market;
            CREATE TABLE market.corporate_action(
                symbol VARCHAR,ex_date DATE,action_type VARCHAR,cash_dividend DECIMAL(18,6),
                bonus_share_ratio DECIMAL(18,8),transfer_share_ratio DECIMAL(18,8),
                rights_issue_ratio DECIMAL(18,8),rights_issue_price DECIMAL(18,6),
                split_ratio DECIMAL(18,8),source_name VARCHAR,id BIGINT,record_date DATE
            );
            CREATE TABLE control.market.security_industry_history(
                symbol VARCHAR,effective_from DATE,effective_to DATE,
                industry VARCHAR,source_name VARCHAR
            )
        """)
        con.execute("""
            CREATE TABLE panel AS SELECT lpad(i::VARCHAR,6,'0')||'.SZ' AS symbol,
                ?::DATE+(j-21)::INTEGER trade_date, j AS seq,
                (1000-i)::DECIMAL(24,10) liquidity_20, (i*.001)::DECIMAL(24,10) volatility_20,
                .15::DECIMAL(24,10) momentum_60,
                CASE WHEN j>1 THEN (i*.001)::DECIMAL(24,10) END AS ret_1d
            FROM range(1,?) a(i) CROSS JOIN range(1,?) b(j)
        """, [start, count+1, sessions+21])
        con.execute("""
            CREATE TABLE market.daily_bar AS SELECT symbol, trade_date,'none' adjust_type,
                NULL::VARCHAR special_treatment_status, 5::DECIMAL(18,4) AS close FROM panel;
            CREATE TABLE control.market.security_status_event AS
                SELECT symbol,trade_date,'normal' status,'daily' source_name,1 batch_id FROM panel;
            INSERT INTO control.market.security_industry_history
                SELECT DISTINCT symbol,DATE '2018-01-01',NULL,'one','source' FROM panel
        """)
        yield con, days, scope.Universe(master, "frozen")


def reference(con, days, universe):
    sections = list(ranks.bands(con, days, universe))
    previous = [(d, [list(row) for row in b]) for d, (b, *_) in sections]
    audit = [(d, n, digest, dropped) for d, (_, n, dropped, digest) in sections]
    return previous, replay.digest(audit)


def run(con, days, universe):
    tape, expected = reference(con, days, universe)
    result, proof = opp.opportunities(con, days, universe, tape)
    assert proof["eligible_sha256"] == expected
    assert proof["sources"]["previous"] == replay.digest(tape)
    assert all(tuple(group) == opp.ARMS for group in result.values())
    return result, proof


def names(items):
    return [c.symbol for c in items]


def test_freeze_exact_prior_rank_and_keep_new_candidates_bounded():
    with market() as (con, days, universe):
        results, proof = run(con, days, universe)
        first = results[days[0]]
        assert names(first["old"]) == list(universe.master)[:16]
        assert names(first["low"]) == list(universe.master)[:24]
        assert names(first["stable"]) == list(universe.master)[:21]
        assert first["old"][0].max_gain == D(".001")
        assert first["sector"] == first["strength"] == first["low"]
        assert first["yield"] == ()
        assert proof["rated"] == 90 and proof["coverage"]["liquid"] == 72
        assert proof["groups"]["old"]["positive"] == 48
        assert proof["groups"]["yield"]["empty"] == 3
        assert proof["groups"]["stable"]["candidates"] == 63
        assert run(con, days, universe) == (results, proof)



@pytest.mark.parametrize("defect", ["sign", "date", "order", "duplicate", "bool", "short"])
def test_block_a_changed_reference(defect):
    with market() as (con, days, universe):
        previous, _ = reference(con, days, universe)
        first = previous[0][1]
        if defect == "sign":
            first[0][1] = 0
        elif defect == "date":
            previous[0] = (days[-1], first)
        elif defect == "order":
            first.reverse()
        elif defect == "duplicate":
            first[1] = first[0]
        elif defect == "bool":
            first[0][1] = True
        else:
            previous.pop()
        with pytest.raises(ValueError):
            opp.opportunities(con, days, universe, previous)


def test_exclusions_before_liquidity_ties_and_original_band_keeps_illiquid_stock():
    with market(12) as (con, days, universe):
        con.execute("""
            INSERT INTO control.market.security_status_event
                SELECT symbol,trade_date,'risk','extra',2 FROM panel WHERE symbol='000001.SZ';
            UPDATE control.market.security_status_event SET source_name=' '
                WHERE symbol='000002.SZ';
            UPDATE control.market.security_status_event SET batch_id=NULL
                WHERE symbol='000003.SZ';
            UPDATE market.daily_bar SET special_treatment_status='ST' WHERE symbol='000004.SZ';
            UPDATE panel SET volatility_20=NULL WHERE symbol='000005.SZ';
            UPDATE panel SET liquidity_20=50;
            UPDATE panel SET volatility_20=0 WHERE symbol='000012.SZ'
        """)
        universe.master.pop(code(6))
        result, proof = run(con, days, universe)
        group = result[days[0]]
        assert proof["removed"] == {"status": 12, "outside": 3, "coverage": 3}
        assert proof["coverage"]["eligible"] == 18
        assert names(group["low"]) == [code(i) for i in range(7, 12)]
        assert group["old"][0].symbol == code(12)
        assert group["old"][0].z is None
        assert group["low"][0].z == D("2.76641668")


def test_keep_unknown_momentum_and_zero_volatility_out_of_strength():
    with market(6) as (con, days, universe):
        con.execute("""
            UPDATE panel SET momentum_60=NULL WHERE symbol='000001.SZ';
            UPDATE panel SET momentum_60=0 WHERE symbol='000002.SZ';
            UPDATE panel SET momentum_60=-.15 WHERE symbol='000003.SZ';
            UPDATE panel SET volatility_20=0 WHERE symbol='000004.SZ'
        """)
        results, proof = run(con, days, universe)
        first = results[days[0]]
        low = {x.symbol: x for x in first["low"]}
        assert low[code(1)].momentum is None and low[code(1)].z is None
        assert low[code(2)].z == 0 and low[code(3)].z == D("-6.45497224")
        assert low[code(4)].z is None and low[code(5)].z == D("3.87298335")
        assert names(first["strength"]) == [code(5)]
        assert first["sector"] == ()
        assert proof["coverage"]["momentum"] == 12
        assert proof["coverage"]["positive"] == 6
        assert proof["groups"]["low"]["unknown_z"] == 6


def test_maximum_uses_twenty_contiguous_returns_before_cut_including_day_itself():
    with market(10) as (con, days, universe):
        con.execute("""
            UPDATE panel SET ret_1d=.99 WHERE seq=2 AND symbol='000001.SZ';
            UPDATE panel SET ret_1d=.85 WHERE seq=21 AND symbol='000002.SZ';
            UPDATE panel SET ret_1d=NULL WHERE seq=2 AND symbol='000003.SZ';
            DELETE FROM panel WHERE seq=2 AND symbol='000004.SZ'
        """)
        results, proof = run(con, days, universe)
        a, b = [results[d] for d in days[:2]]
        assert [x.max_gain for x in a["low"][:4]] == [D(".99"), D(".85"), None, None]
        assert names(a["stable"]) == [code(i) for i in (2, 5, 6, 7, 8)]
        assert names(b["stable"]) == [code(i) for i in (1, 3, 4, 5, 6, 7, 8)]
        assert proof["coverage"]["max20"] == 22


def test_tied_max_exclusion_uses_code_and_no_cash_or_sector_fallback():
    with market(13) as (con, days, universe):
        con.execute("""
            UPDATE panel SET ret_1d=0;
            DELETE FROM control.market.security_industry_history
        """)
        result, proof = run(con, days, universe)
        first = result[days[0]]
        assert names(first["stable"]) == [code(i) for i in range(3, 12)]
        assert first["yield"] == first["sector"] == ()
        assert proof["coverage"]["unknown_industry"] == 33
        con.execute("UPDATE control.market.security_status_event SET status='unknown'")
        result, proof = run(con, days, universe)
        assert all(not entries for group in result.values() for entries in group.values())
        assert proof["rated"] == 0



def dividends(con, n, *, start=2021):
    con.execute("""
        INSERT INTO market.corporate_action
            (symbol,ex_date,action_type,cash_dividend,source_name,id)
        SELECT lpad(i::VARCHAR,6,'0')||'.SZ',make_date(y,9,10),'cash_dividend',i*.1,
               'source',i*10000+y
        FROM range(1,?) a(i) CROSS JOIN range(?,?) b(y)
    """, [n+1, start, start+3])


def test_income_ranking_requires_three_closed_years_and_unadjusted_close():
    with market(14) as (con, days, universe):
        dividends(con, 10)
        con.execute("""
            UPDATE market.daily_bar SET close=1 WHERE symbol='000003.SZ';
            INSERT INTO market.corporate_action (symbol,ex_date,action_type,cash_dividend,
                source_name,id,record_date) VALUES
                ('000002.SZ','2021-11-09','cash_dividend',4,'source',1,'2021-11-08'),
                ('000001.SZ','2024-01-02','cash_dividend',99,'source',2,NULL),
                ('000003.SZ','2024-01-04','mixed',.4,'source',3,NULL)
        """)
        results, proof = run(con, days, universe)
        assert names(results[days[0]]["yield"]) == [code(2), code(3)]
        assert names(results[days[1]]["yield"]) == [code(2), code(10)]
        assert proof["coverage"]["three_year_cash"] == 28
        assert proof["coverage"]["yield_top"] == 6
        first_day_only, _ = run(con, days[:1], universe)
        assert first_day_only[days[0]] == results[days[0]]


def test_income_removes_unverified_or_mixed_history_and_no_event_year():
    with market(14) as (con, days, universe):
        dividends(con, 10)
        con.execute("""
            DELETE FROM market.corporate_action WHERE symbol='000010.SZ' AND year(ex_date)=2022;
            UPDATE market.corporate_action SET source_name=' ' WHERE id=92022;
            UPDATE market.corporate_action SET bonus_share_ratio=.1 WHERE id=82022;
            UPDATE market.corporate_action SET rights_issue_ratio=.1 WHERE id=72022;
            UPDATE market.corporate_action SET record_date=ex_date WHERE id=62022;
            UPDATE market.corporate_action SET action_type='mixed' WHERE id=52022;
            UPDATE market.corporate_action SET id=0 WHERE id=42022;
            UPDATE market.corporate_action SET cash_dividend=0 WHERE id=32022;
            INSERT INTO market.corporate_action
                (symbol,ex_date,action_type,cash_dividend,source_name,id) VALUES
                ('000002.SZ','2023-09-10','cash_dividend',.2,'second',6)
        """)
        results, proof = run(con, days, universe)
        assert proof["coverage"]["three_year_cash"] == 3
        assert names(results[days[0]]["yield"]) == [code(1)]


def test_income_rolling_year_discards_old_bad_action_and_rolls_current_cash():
    with market(4, start=date(2023, 12, 31), sessions=2) as (con, days, universe):
        dividends(con, 2, start=2020)
        con.execute("""
            UPDATE market.corporate_action SET transfer_share_ratio=.1 WHERE id=22020;
            INSERT INTO market.corporate_action (symbol,ex_date,action_type,cash_dividend,
                source_name,id) VALUES
                ('000002.SZ','2023-12-31','cash_dividend',.1,'source',8)
        """)
        results, proof = run(con, days, universe)
        assert names(results[days[0]]["yield"]) == [code(1)]
        assert names(results[days[1]]["yield"]) == [code(2)]
        assert proof["coverage"]["three_year_cash"] == 2


def test_industry_effective_from_inclusive_to_exclusive_and_ambiguous_history_blocks():
    with market(8) as (con, days, universe):
        con.execute("""
            UPDATE control.market.security_industry_history SET effective_to='2024-01-04'
                WHERE symbol='000001.SZ';
            INSERT INTO control.market.security_industry_history
                VALUES ('000001.SZ','2024-01-05',NULL,'next','later');
            UPDATE control.market.security_industry_history SET source_name=''
                WHERE symbol='000002.SZ'
        """)
        results, proof = run(con, days, universe)
        assert [results[d]["low"][0].industry for d in days] == ["one", "unknown", "next"]
        assert all(results[d]["low"][1].industry == "unknown" for d in days)
        assert names(results[days[1]]["sector"]) == [code(i) for i in range(3, 8)]
        before, _ = run(con, days[:1], universe)
        assert before[days[0]] == results[days[0]]
        assert proof["coverage"]["unknown_industry"] == 4
        con.execute("""
            INSERT INTO control.market.security_industry_history
                VALUES ('000001.SZ','2024-01-04',NULL,'another','new')
        """)
        with pytest.raises(ValueError, match="overlapping"):
            run(con, days, universe)


def test_industry_median_uses_negatives_excludes_missing_and_rotates_by_strength():
    with market(30) as (con, days, universe):
        con.execute("""
            UPDATE control.market.security_industry_history SET industry=CASE
              WHEN symbol<'000006.SZ' THEN 'Z'
              WHEN symbol<'000011.SZ' THEN 'Y'
              WHEN symbol<'000016.SZ' THEN 'X'
              WHEN symbol<'000021.SZ' THEN 'W'
              ELSE 'V' END;
            UPDATE panel SET momentum_60=CASE
              WHEN symbol IN ('000011.SZ','000012.SZ','000013.SZ') THEN -.05
              WHEN symbol='000016.SZ' THEN NULL
              WHEN symbol BETWEEN '000006.SZ' AND '000010.SZ' THEN .20
              ELSE .15 END
        """)
        results, proof = run(con, days, universe)
        expected = [code(i) for i in (6, 1, 7, 2, 8, 3, 9, 4, 10, 5)]
        assert names(results[days[0]]["sector"]) == expected
        counts = proof["coverage"]
        assert counts["industries"] == 15
        assert counts["industries_five"] == 9 and counts["industries_ranked"] == 6
        assert counts["sector_qualified"] == 30
        con.execute("UPDATE panel SET momentum_60=.15 WHERE symbol<'000011.SZ'")
        changed, _ = run(con, days, universe)
        assert names(changed[days[0]]["sector"])[:4] == [code(i) for i in (1, 6, 2, 7)]



def test_a_dividend_record_before_listing_is_not_evidence():
    with market(4) as (con, days, universe):
        dividends(con, 2)
        con.execute("""
            UPDATE market.corporate_action SET record_date='2009-12-31' WHERE id=22022
        """)
        results, _ = run(con, days, universe)
        assert names(results[days[0]]["yield"]) == [code(1)]


def test_real_adjustment_panel_daily_sd_and_reset_across_suspension():
    with market(2, sessions=46) as (con, days, universe):
        con.execute("""
            CREATE TABLE sessions AS SELECT DISTINCT trade_date,seq FROM panel;
            CREATE TABLE security AS SELECT DISTINCT symbol,'stock' security_type,
                DATE '2010-01-01' AS list_date,NULL::DATE AS delist_date FROM panel;
            CREATE VIEW actions AS FROM market.corporate_action;
            CREATE OR REPLACE TABLE market.daily_bar AS
                SELECT symbol,trade_date,'none' adjust_type,NULL::VARCHAR special_treatment_status,
                    (5+seq*.01)::DECIMAL(18,4) AS close,5::DECIMAL(18,4) AS open,
                    1000 AS volume,5000::DECIMAL(18,2) AS amount,'stock' AS security_type,
                    'trusted' AS quality_status,false AS is_suspect,
                    (symbol='000002.SZ' AND seq=45) AS is_suspended
                FROM panel;
            DROP TABLE panel
        """)
        ranks.ref.build_history(con, break_ambiguous_actions=True)
        result, _ = run(con, days[-2:], universe)
        first = {x.symbol: x for x in result[days[-2]]["low"]}
        assert first[code(1)].volatility == pstdev(
            [D(1)/i for i in range(546, 565)]
        ).quantize(D(".0000000001"))
        assert first[code(1)].momentum == (D(60)/505).quantize(D(".0000000001"))
        assert first[code(1)].max_gain == (D(1)/545).quantize(D(".0000000001"))
        assert first[code(2)].volatility == first[code(1)].volatility
        assert first[code(2)].max_gain is first[code(2)].momentum is None
        last = {x.symbol: x for x in result[days[-1]]["low"]}
        assert last[code(2)].max_gain == (D(1)/546).quantize(D(".0000000001"))
        assert last[code(2)].momentum is None
