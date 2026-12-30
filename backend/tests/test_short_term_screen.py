from datetime import date, timedelta
from decimal import Decimal as D

import duckdb
import pytest

from scripts.research import (
    short_term_breadth as breadth,
    short_term_screen as screen,
    short_term_statistics as stats,
)


def signal(name, *, vol=1, volume="-0.3", rev="0.01", trend=1, m20=1, liquid=1):
    return stats.Signal(name, D(liquid), D(vol), D(trend), D(m20), D(rev), D(volume))


def test_liquidity_then_coverage_ties_and_boundaries():
    rows = [
        signal("A"), signal("B", volume="-0.2"), signal("C", rev="-0.08"),
        signal("D", rev="-0.01"), signal("E", trend=0, m20=0),
        signal("F", vol=2, m20=0), signal("G", vol=3, m20=0),
        signal("H")._replace(m60=None), signal("I"), signal("J"),
    ]
    groups, broad, counts = stats.cohorts(rows[::-1])
    assert len(groups) == 7 and broad
    assert counts == dict(eligible=10, liquid=8, complete=7)
    assert groups["A"] == ["P", "W", "L", "T", "R", "Q"]
    assert groups["B"][-1] == "C"
    assert groups["C"][-1] == "M" and groups["D"][-1] == "T"
    assert groups["E"] == ["P", "W", "L"] and groups["F"] == ["P", "W"]
    assert set(groups) == set("ABCDEFG")
    assert not stats.cohorts([signal("a"), signal("b", m20=0)])[1]
    with pytest.raises(ValueError, match="duplicated"):
        stats.cohorts([rows[0], rows[0]])


def test_next_open_label_does_not_capture_the_gap_or_require_a_future_fill():
    day = date(2026, 2, 13)
    first = (D("10"), True, False, True)
    one = (D("11"), False, False, True)
    five = (D("9"), True, True, False)
    missing = (None,)*4
    rows = [
        (day, *signal(str(i)), D("8"), D("-0.1"), *first, *one, *five, *missing)
        for i in range(13)
    ]
    now, _ = stats.section(day, rows)
    assert now.sizes["Q"] == 11
    assert now.labels["Q", 0].average == 2500
    assert now.labels["Q", 1].average == 1000
    assert now.labels["Q", 1].full_bands == 0
    assert now.labels["Q", 5].average == -1000
    assert now.labels["Q", 5].direction_risk == now.labels["Q", 5].status_risk == 11
    assert now.labels["Q", 10].average is None
    assert now.advances == 0 and now.declines == 11
    later, _ = stats.section(day, [(*row[:10], *missing*4) for row in rows])
    assert later.sizes == now.sizes and later.broad == now.broad
    assert not later.labels["Q", 5].valid
    assert stats.Label(valid=9, total=D("9")).average is None


def test_query_keeps_unresolved_future_but_cannot_bridge_a_missing_session():
    with duckdb.connect() as c:
        c.execute("""
            CREATE SCHEMA market;
            CREATE TABLE market.daily_bar AS
              SELECT '600000.SH' symbol, DATE '2025-01-01'+n::INT trade_date,
                     10 AS open,11 AS limit_up,9 AS limit_down,
                     NULL::VARCHAR AS special_treatment_status
              FROM range(12) t(n);
            CREATE TABLE market.security_status_event AS
              SELECT symbol,trade_date,'normal' status,'source' source_name,1 batch_id
              FROM market.daily_bar WHERE trade_date<'2025-01-03';
            CREATE TABLE label_bars AS
              SELECT symbol,trade_date,trade_date-DATE '2025-01-01' AS seq,
                     (trade_date>DATE '2025-01-04')::INT AS segment,10.00 AS adjusted_open
              FROM market.daily_bar WHERE trade_date<>DATE '2025-01-04';
            CREATE TABLE panel AS
              SELECT symbol,trade_date,seq,10.00 AS close,1.00 AS liquidity_20,0.01 AS ret_1d,
                     0.02 AS volatility_20,0.1 AS momentum_60,0.03 AS momentum_20,
                     0.04 AS reversal_5,-0.25 AS abnormal_volume_pressure
              FROM label_bars;
            UPDATE market.daily_bar SET open=11 WHERE trade_date=DATE '2025-01-02';
        """)
        day = date(2025, 1, 1)
        screen.prepare_quotes(c, day, date(2025, 1, 12))
        rows = [(d, list(items)) for d, items in screen.observations(c, day, date(2025, 1, 3))]
        assert [t[0] for t in rows] == [day, day+timedelta(days=1)]
        row = rows[0][1][0]
        assert row[10:14] == (D("10"), True, True, True)
        assert row[14:18] == (D("10"), True, False, False)
        assert row[18:] == (None,)*8


def test_cost_uses_both_actual_dates_and_minimum_brokerage():
    first = date(2026, 1, 5)
    second = date(2026, 1, 12)
    assert stats.cost(first, second, False) == D("24.01")*10000/6250
    assert stats.cost(first, second, True) == D("68.43")*10000/6250
    assert stats.cost(date(2022, 1, 3), date(2022, 1, 10), False) > stats.cost(first, second, False)


def test_month_end_leap_year_and_holiday_overrun():
    assert stats.month_after(date(2024, 1, 31)) == date(2024, 2, 29)
    assert stats.month_after(date(2025, 1, 31)) == date(2025, 2, 28)
    assert stats.month_after(date(2025, 12, 31)) == date(2026, 1, 31)
    sample = [date(2024, 9, 13), date(2024, 10, 11), date(2024, 10, 22)]
    assert stats.spans(sample, 2) == dict(entries=1, beyond_month=1, longest_days=39)


def test_newey_west_uses_elapsed_sessions_and_pairwise_grid():
    values = {0: D(0), 2: D(2)}
    assert stats.hac(values, lag=1) == stats.hac(values, lag=0)
    assert stats.hac(values, lag=2)[0] > stats.hac(values, lag=1)[0]
    assert stats.hac({0: D(5)}) is None
    assert stats.hac({1: D(3), 2: D(3)}) == [3, 3]
    days = [date(2025, 1, i+1) for i in range(16)]
    missing, full = stats.Label(), stats.Label(10, total=D(500))
    daily = [
        stats.Day(d, True, {}, {("Q", 5): full, ("C", 5): full if i else missing}, 7, 3)
        for i, d in enumerate(days[:5])
    ]
    summary, pairs = stats.primary(daily, days, range(5))
    assert summary["n"] == 4 and summary["a"] == 50 and summary["diff"] == 0
    assert set(pairs) == {1, 2, 3, 4}
    with pytest.raises(ValueError, match="time-series gap"):
        stats.summarize(days, daily[1:])


def _ex_date_panel(split):
    day = date(2025, 3, 6)
    with duckdb.connect() as con:
        con.execute("""
            CREATE SCHEMA market;
            CREATE TABLE sessions AS
              SELECT DATE '2025-01-01'+(i-1)::INT AS trade_date,i AS seq FROM range(1,77) t(i);
            CREATE TABLE security AS SELECT '600000.SH' AS symbol, 'stock' AS security_type,
              DATE '2000-01-01' AS list_date, NULL::DATE AS delist_date;
            CREATE TABLE market.daily_bar AS
              SELECT symbol,trade_date,security_type, 'trusted' AS quality_status,
                     false AS is_suspect,false AS is_suspended, 'none' AS adjust_type,
                     NULL::VARCHAR AS special_treatment_status, NULL::INT AS limit_up,
                     NULL::INT AS limit_down, 10.00 AS open,
                     (10+(seq%2)*0.1)::DECIMAL(12,4) AS close, seq*100 AS volume,
                     seq*1000 AS amount
              FROM sessions CROSS JOIN security;
            CREATE TABLE market.security_status_event AS
              SELECT symbol,trade_date,'normal' AS status, 'archive' AS source_name, 1 AS batch_id
              FROM market.daily_bar;
            CREATE TABLE actions AS SELECT '600000.SH' AS symbol,
              DATE '2025-03-09' AS ex_date, 0 AS cash_dividend,1 AS bonus_share_ratio,
              0 AS transfer_share_ratio,0 AS rights_issue_ratio,0 AS rights_issue_price,
              NULL AS split_ratio,'bonus_share' AS action_type
        """)
        if split:
            con.execute("""
                UPDATE market.daily_bar SET open=5.50, close=5.50, volume=volume*2
                WHERE trade_date>=DATE '2025-03-09'
            """)
        else:
            con.execute("DELETE FROM actions")
        screen.pv.build_history(con, break_ambiguous_actions=True, include_label_bars=True)
        screen.prepare_quotes(con, day, day+timedelta(days=11))
        return next(items for _, rows in screen.observations(con, day, day) for items in rows)


def test_later_bonus_shares_do_not_change_signal_or_generate_a_fake_loss():
    before, after = _ex_date_panel(False), _ex_date_panel(True)
    assert before[:18] == after[:18] and None not in after[:10]
    assert before[18] == 10 and after[18] == 11


def test_timing_requires_two_selloffs_first_majority_and_non_overlapping_starts():
    even, down, up = (5, 4, 10), (1, 7, 10), (6, 3, 10)
    start = [even]*18 + [down, down]
    tape = start + [up, up, down, up, down, up]
    raw, kept, _ = breadth.events(tape)
    assert raw == [20, 23, 25] and kept == [20, 25]
    assert breadth.events(tape[:23])[1] == [20]
    assert not breadth.events(start + [even]*4 + [up])[0]
    assert not breadth.events(start + [even])[0]
    assert not breadth.events([even]*20 + [down, up])[0]
    with pytest.raises(ValueError, match="unusable"):
        breadth.events([(0, 0, 5)])


def test_breadth_thrust_rearms_only_after_new_low_and_discards_stale_lows():
    low, high, flat = (3, 7, 12), (8, 0, 15), (5, 5, 10)
    # 30% EMA, three updates with 100% advancing (unchanged excluded).
    sequence = [low]*20 + [high]*10
    assert breadth.events(sequence)[2] == [22]
    assert breadth.events(sequence+[low]*20+[high]*10)[2] == [22, 52]
    assert not breadth.events([low]*20+[flat]*12+[high]*10)[2]
    assert not breadth.events([(4, 6, 10)]*20+[high]*10)[2]


def test_timing_only_uses_pool_labels_and_reports_unselected_days():
    days = [date(2025, 1, 1)+timedelta(days=i) for i in range(37)]
    tape = [(5, 5)]*18 + [(3, 7)]*2 + [(6, 4), (6, 4), (5, 5), (2, 8), (2, 8), (6, 4)]
    rows = []
    for i, (up, down) in enumerate(tape):
        label = stats.Label(valid=10, total=D(10*i))
        labels = {("P", h): label for h in (0, *stats.HORIZONS)}
        rows.append(stats.Day(days[i], False, {"P": 10}, labels, up, down))
    result = breadth.study(days, rows)
    assert result["events"]["n"] == 2 and result["other"]["days"] == 4
    assert result["events"]["mean"] == D("22.5")
    assert result["events"]["without_best"] == 20
    assert result["events"]["worst"] == (days[20], D(20))
    assert result["years"][2025]["other_bps"] == D("22.5")
    rows[25].labels["P", 5].valid = 9
    with pytest.raises(ValueError, match="incomplete pool day"):
        breadth.study(days, rows)
