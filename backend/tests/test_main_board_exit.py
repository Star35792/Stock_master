from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace

import duckdb
import pytest

from scripts.research import main_board_exit as e, replay_main_board_exit as run

DAY = date(2026, 1, 6)


def test_exact_review_signs_are_bound_to_the_signal_source():
    with duckdb.connect() as con:
        con.execute("""
            CREATE TEMP TABLE panel AS SELECT * FROM (
                VALUES ('a', DATE '2026-01-06', 0.01), ('b', DATE '2026-01-06', NULL),
                       ('c', DATE '2026-01-06', 0.00)
            ) t(symbol,trade_date,momentum_60)
        """)
        signs, meta = e.observations(con, [(DAY, [("a", 1), ("c", 0)])])
        assert dict(signs) == {(DAY, "a"): 1, (DAY, "b"): None, (DAY, "c"): 0}
        assert meta["observations"] == 3
        with pytest.raises(TypeError):
            signs[DAY, "b"] = 1
        with pytest.raises(ValueError):
            e.observations(con, [(DAY, [("a", 0)])])
        con.execute("INSERT INTO panel SELECT * FROM panel LIMIT 1")
        with pytest.raises(ValueError):
            e.observations(con, [(DAY, [])])


def test_only_real_original_positions_can_trigger_once():
    b = e.account("defer_floor", None).book
    b.original = set("abcdef")
    b.positions = dict.fromkeys("abcdeg", 100)
    b.deferred_buys = {"a": 300, "b": 300}
    b.retry_sells = {"a": 50}
    b.signs = {(DAY, s): int(s == "b") for s in "abcdfg"}
    inputs = SimpleNamespace(
        quotes={(s, DAY): SimpleNamespace(is_suspended=False) for s in b.positions},
        marks={("c", DAY)}, suspended_days={("d", DAY)},
    )
    for elapsed in (20, 40):
        b.review(DAY, inputs, elapsed)
    assert b.exiting == {"a"}
    assert b.retry_sells == {"a": 0} and b.deferred_buys == {"b": 300}
    audit = b.verification()
    assert audit["triggered"] == audit["outstanding"] == 1
    assert audit["inspected"] == 9 and audit["unknown"] == 6 and audit["positive"] == 2
    with pytest.raises(ValueError):
        b.review(DAY, inputs, 21)


def test_review_clock_runs_after_mark_and_before_the_next_close(monkeypatch):
    b = e.account("base", None).book
    b.started = 1
    reviews = []
    monkeypatch.setattr(b, "review", lambda day, inputs, n: reviews.append((day, n)))
    for i in range(1, 62):
        b.mark(i, None)
    assert reviews == [(21, 20), (41, 40)]


def test_tail_is_measured_on_the_old_interval_and_pass_requires_strict_changes():
    def ledger(xs):
        return SimpleNamespace(daily=[SimpleNamespace(total_equity=D(x)) for x in xs])

    row = run.tail(list("abcde"), ledger([100, 100, 80, 120, 96]), ledger([100, 90, 99, 120, 70]))
    assert row == dict(peak="b", trough="c", old=D("-.2"), new=D(".1"))
    before = dict(p90=2, worst=3)
    after = dict(p90=1, worst=2)
    win = dict(n=57, return_gain=D(".01"))
    assert run.passed(before, after, win)
    assert not run.passed(before, after, dict(n=0))
    assert not run.passed(before, {**after, "worst": 3}, win)
    assert not run.passed(before, after, {**win, "return_gain": 0})
