from datetime import date
from decimal import Decimal as D

import duckdb
import pytest

from scripts.research import freeze_small_stock_downside as freeze

ORD, DOWN = freeze.RISKS
NAMES = [f"{600000+i}.SH" for i in range(32)]


def test_full_sample_ranks_before_filtering_and_project_rank_agreement():
    rows = [(s, D(i//3+1), D((i*5)%9), D((i*3)%7)) for i, s in enumerate(NAMES)]
    allowed = set(NAMES[:18])
    orders, count, selected = freeze.sections(rows, allowed)
    assert selected == NAMES[:18] and count == 32 and orders[ORD] != orders[DOWN]
    assert freeze.sections(rows[:18], allowed)[0] != orders
    day = date(2019, 6, 3)
    with duckdb.connect() as con:
        con.execute("""
            CREATE TABLE panel(
                trade_date DATE, symbol VARCHAR, liquidity_20 DECIMAL(24,10),
                volatility_20 DECIMAL(24,10), downside_volatility_20 DECIMAL(24,10)
            )
        """)
        con.executemany("INSERT INTO panel VALUES (?, ?, ?, ?, ?)", [(day, *r) for r in rows])
        freeze.audit_rank(con, day, allowed, orders, count)
        with pytest.raises(ValueError, match="rank drift"):
            freeze.audit_rank(con, day, allowed, orders | {DOWN: orders[ORD]}, count)


def test_nulls_are_not_filled_and_tied_names_sorted():
    rows = [(s, D(1), D(0), D(0)) for s in NAMES[:16]]
    sample = set(NAMES)
    orders, rated, selected = freeze.sections(rows+[(NAMES[16], None, None, None)], sample)
    assert orders[ORD] == orders[DOWN] == selected == NAMES[:16] and rated == 16
    for extra in (
        (NAMES[16], D(1), D(0), None), (NAMES[16], D(1), D("NaN"), D(1)),
        (NAMES[16], D(1), D(-1), D(1)), rows[-1],
    ):
        with pytest.raises(ValueError):
            freeze.sections(rows+[extra], sample)
    with pytest.raises(ValueError, match="insufficient"):
        freeze.sections(rows, sample-{NAMES[0]})


def test_each_phase_and_factor_keeps_only_its_own_prior_targets_across_session_1970():
    memory = {}
    left, right = NAMES[:16], NAMES[16:]
    for sequence in range(1970):
        choices = {ORD: left, DOWN: right} if sequence % 20 == 10 else {ORD: right, DOWN: left}
        freeze.select_day(choices, memory, sequence)
    assert len(memory) == 40
    orders = {ORD: left[8:]+left[:8], DOWN: right[8:]+right[:8]}
    picks = freeze.select_day(orders, memory, 1970)
    assert picks[ORD] == left[:8] and picks[DOWN] == right[:8]
    picks[ORD].clear()
    assert list(memory[ORD, 10][1]) == left[:8]
    with pytest.raises(ValueError, match="non-continuous"):
        freeze.select_day(orders, memory, 1970)
    with pytest.raises(ValueError):
        freeze.select_day(orders, {}, 1970)
    assert freeze.retain(left, right[:8]) == left[:8]
    with pytest.raises(ValueError):
        freeze.retain(left, left[:5])


def snapshot(shock):
    with duckdb.connect() as con:
        con.execute("""
            CREATE SCHEMA market;
            CREATE TABLE sessions AS
            SELECT date '2022-01-01' + i::INTEGER AS trade_date, i+1 AS seq FROM range(62) t(i);
            CREATE TABLE security AS
            SELECT (600000+i)::VARCHAR || '.SH' AS symbol, 'stock' AS security_type,
                   date '2022-01-01' AS list_date, NULL::DATE AS delist_date
            FROM range(22) t(i);
            CREATE TABLE market.daily_bar AS
            SELECT symbol, trade_date, 'stock' AS security_type, 'trusted' AS quality_status,
              'none' AS adjust_type, false AS is_suspended, false AS is_suspect, 10 AS open,
              (10+(seq%3)*0.1)::DECIMAL(14,4) AS close, 100 AS volume, 200+seq AS amount
            FROM sessions CROSS JOIN security WHERE NOT (seq=10 AND symbol='600001.SH');
            CREATE TABLE actions AS SELECT '' AS symbol, NULL::DATE AS ex_date,
              0 AS cash_dividend, 0 AS bonus_share_ratio, 0 AS transfer_share_ratio,
              0 AS rights_issue_ratio, 0 AS rights_issue_price, NULL AS split_ratio,
              'cash_dividend' AS action_type WHERE 1=0
        """)
        if shock:
            con.execute("""
                UPDATE market.daily_bar SET close=1
                WHERE trade_date > '2022-01-30' AND symbol='600000.SH'
            """)
        freeze.ref.build_history(con, break_ambiguous_actions=True)
        result = {}
        for day in [20, 29, 30, 31]:
            rows = con.execute("""
                SELECT symbol, liquidity_20, volatility_20, downside_volatility_20
                FROM panel WHERE seq=? ORDER BY symbol
            """, [day]).fetchall()
            result[day] = freeze.sections(rows, set(NAMES))
        return result


def test_gap_breaks_twenty_day_window_and_future_price_does_not_rewrite_history():
    base, changed = snapshot(False), snapshot(True)
    for day, counted in [(20, 21), (29, 21), (30, 22)]:
        assert base[day] == changed[day]
        assert base[day][1] == counted
    assert base[31] != changed[31]


def test_mathematically_equal_combined_percentiles_do_not_sort_by_roundoff():
    rows = [(s, D(i+1), D((i+1)%16), D((i+1)%16)) for i, s in enumerate(NAMES[:16])]
    orders, count, _ = freeze.sections(rows, set(NAMES))
    assert count == 16
    expected = [NAMES[15], *NAMES[:15]]
    assert orders[ORD] == orders[DOWN] == expected
    assert freeze.retain(orders[ORD], []) == [*NAMES[:7], NAMES[15]]
    assert freeze.twice_ranks(dict(a=D(1), b=D(1), c=D(3))) == {"a": 1, "b": 1, "c": 4}
