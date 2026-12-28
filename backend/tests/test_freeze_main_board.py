from datetime import date, timedelta
from decimal import Decimal as D

import duckdb
import pytest

from scripts.research import freeze_main_board as ranks, main_board_eligibility as scope

TODAY = date(2022, 2, 1)
A, B, X = "000001.SZ", "000002.SZ", "300001.SZ"


def master(*symbols):
    return scope.Universe({
        s: scope.Listing(
            s, s[:6], s[-2:], "stock", "CNY", date(2010, 1, 1), None,
        ) for s in symbols
    }, "")


def test_excluded_extremes_do_not_distort_either_rank():
    rows = [
        (A, D(1), D(1), D("0.3"), True, None),
        (B, D(3), D(2), D("0.0"), True, "normal"),
    ]
    other = [
        ("000003.SZ", D(2), D(1000), D(1), True, "*ST"),
        ("000004.SZ", D(2), D(1000), D(1), False, ""),
        ("000005.SZ", D(2), D(1000), D(1), None, None),
        ("000006.SZ", D(2), None, D(1), True, "none"),
        (X, D(2), D(1000), D(1), True, None),
    ]
    universe = master(*(r[0] for r in rows + other))
    left = ranks.rank_day(TODAY, universe, rows, check=True)
    right = ranks.rank_day(TODAY, universe, rows + other, check=True)
    assert left[0] == right[0] == [(A, 1), (B, 0)]
    assert left[1] == right[1] == 2 and left[3] == right[3]
    assert right[2] == {"outside": 1, "status": 3, "coverage": 1}


def test_source_conflicts_missing_lineage_and_treatment_excluded_before_ranking():
    with duckdb.connect() as con:
        con.execute("""
            ATTACH ':memory:' AS control;
            CREATE SCHEMA control.market;
            CREATE SCHEMA market;
            CREATE TABLE panel AS
            SELECT symbol, DATE '2022-02-01' trade_date, 1.0 liquidity_20, 2.0 volatility_20,
                   NULL::DECIMAL(24,10) momentum_60
            FROM (SELECT unnest(['000001.SZ','000002.SZ','000003.SZ','000004.SZ']) symbol);
            CREATE TABLE market.daily_bar AS
            SELECT symbol,trade_date,'none' adjust_type,
                   CASE WHEN symbol='000004.SZ' THEN 'st' END special_treatment_status FROM panel;
            CREATE TABLE control.market.security_status_event AS
            SELECT symbol,trade_date,'normal' status,'a' source_name,
                   CASE WHEN symbol!='000003.SZ' THEN 1 END batch_id FROM panel;
            INSERT INTO control.market.security_status_event VALUES
                ('000002.SZ','2022-02-01','st','b',2);
        """)
        pool = master(A, B, "000003.SZ", "000004.SZ")
        (day, (tape, n, exc, _)), = ranks.bands(con, [TODAY], pool)
        assert day == TODAY and tape == [(A, None)] and n == 1 and exc == {"status": 3}


def test_no_coverage_and_duplicate_or_invalid_inputs():
    assert ranks.rank_day(TODAY, master(A), [], check=True)[0] == []
    row = (A, D(1), D(), None, True, "")
    with pytest.raises(ValueError, match="duplicate"):
        ranks.rank_day(TODAY, master(A), [row, row])
    with pytest.raises(ValueError, match="invalid"):
        ranks.rank_day(TODAY, master(A), [(A, D(1), D("-0.01"), None, True, "")])
    with pytest.raises(ValueError, match="independent"):
        ranks.verify_rank({A: (D(1), D(1), None)}, [B])


def test_each_frequency_uses_its_own_last_decision_and_recent_starts_empty():
    names = [f"{i:06d}.SZ" for i in range(1, 17)]
    old, new = names[:8], names[8:]
    days = [TODAY + timedelta(days=i) for i in range(121)]
    tape = []
    for i, d in enumerate(days):
        members = old if i < 20 else new if i < 60 else new + old
        tape.append((d, [(s, 1) for s in members]))
    fast = ranks.schedules(tape, 20)
    slow = ranks.schedules(tape, 60)
    for d in days[:20]:
        assert fast[d] == slow[d]
    assert list(fast[days[60]]["half"]) == new
    assert list(slow[days[60]]["half"]) == old
    assert list(slow[days[120]]["half"]) == old
    fresh = ranks.schedules(tape[60:], 60)
    assert list(fresh[days[60]]["half"]) == new


def test_variable_budget_can_reach_zero_or_one_and_matches_spread():
    for n in range(9):
        for k in range(n+1):
            items = [(str(i), 1 if i < k else None) for i in range(n)]
            arms = ranks.allocate(items, ranks.select(items, ()))
            assert set(arms) == set(ranks.ARMS)
            assert sum(arms["full"].values()) == D(n)/8
            assert sum(arms["half"].values()) == D(n)/16
            assert sum(arms["trend"].values()) == sum(arms["spread"].values()) == D(k)/8
            assert len(arms["spread"]) == (n if k else 0)
    assert all(not v for v in ranks.allocate([], ranks.select([], [A])).values())


@pytest.mark.parametrize("bad", [[(A, 1), (A, 0)], [(A, 2)], [(B, True)]])
def test_reject_corrupted_rank_tape(bad):
    with pytest.raises(ValueError):
        ranks.schedules([(TODAY, bad)], 20)


def test_exact_ties_stop_at_sixteen_and_empty_decisions_reset_memory():
    names = [f"{i:06d}.SZ" for i in range(1, 18)]
    sample = [(s, D(1), D(2), None, True, None) for s in names]
    order, n, *_ = ranks.rank_day(TODAY, master(*names), sample, check=True)
    assert n == 17 and [s for s, _ in order] == names[:16]
    tape = [(TODAY + timedelta(days=i), []) for i in range(41)]
    tape[0] = (TODAY, order[8:])
    tape[-1] = (tape[-1][0], order)
    plans = ranks.schedules(tape, 20)
    assert plans[tape[20][0]]["full"] == {}
    assert list(plans[tape[40][0]]["full"]) == names[:8]
