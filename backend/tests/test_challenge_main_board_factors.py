from collections import Counter
from datetime import date, timedelta
from decimal import Decimal as D
from itertools import product
from types import SimpleNamespace

import duckdb
import pytest

from scripts.research import challenge_main_board_factors as study

FIRST = date(2020, 1, 1)


def daily(count):
    return [
        (FIRST+timedelta(days=i), [("b", 1), ("a", int(i % 3 != 0)), ("c", None)])
        for i in range(count)
    ]


def test_industry_labels_follow_effective_date_and_fail_on_overlap():
    with duckdb.connect() as con:
        con.execute("""
            ATTACH ':memory:' AS control;
            CREATE SCHEMA control.market;
            CREATE TABLE control.market.security_industry_history AS SELECT *
              FROM (VALUES
               ('a',date '2019-12-01',date '2020-01-02','old','source'),
               ('a',date '2020-01-02',NULL,'new','source'),
               ('b',date '2020-01-02',NULL,'unknown','source'),
               ('c',date '2018-01-01',NULL,'  ','source')
              ) t(symbol,effective_from,effective_to,industry,source_name);
        """)
        next_day = FIRST+timedelta(days=1)
        current = {
            FIRST: {"a": "old", "c": "  "},
            next_day: {"a": "new", "b": "unknown", "c": "  "},
        }
        assert study.industries(con, daily(2), current) == {
            FIRST: {"a": "old", "b": None, "c": None},
            next_day: {"a": "new", "b": None, "c": None},
        }
        with pytest.raises(ValueError, match="inconsistent"):
            study.industries(con, daily(1), {FIRST: {"a": "new"}})
        con.execute("""
            INSERT INTO control.market.security_industry_history
            VALUES ('a','2019-12-02',NULL,'old','source')
        """)
        with pytest.raises(ValueError, match="overlapping"):
            study.industries(con, daily(2), current)


def test_rotation_preserves_order_within_rounds_and_falls_back_on_missing_tags():
    entries = [(s, 1) for s in "jihgfedcba"]
    tags = dict.fromkeys("abcdefghij", "bank") | {"a": "oil", "b": "tech"}
    prior = ("h", "g", "d", "c", "f", "e", "i", "j")
    chosen = study.rotate(entries, prior, tags)
    assert chosen == tuple(sorted("jihgfeab"))
    assert study.rotate(entries, prior, tags | {"a": None}) == tuple(sorted(prior))
    assert study.rotate(entries, ("c", "d"), tags) == tuple(sorted("cdjihgab"))
    with pytest.raises(ValueError, match="industry"):
        study.rotate(entries, (), {})


def test_twice_mean_rank_tilt_is_bounded_and_budget_neutral_with_ties():
    for n in range(9):
        weights = dict.fromkeys(range(n), D("0.125"))
        for values in product((3, 19), repeat=n):
            scores = dict(enumerate(values))
            actual = study.tilt(weights, scores)
            assert actual.keys() == weights.keys()
            assert sum(actual.values()) == D(n)/8
            for i, w in actual.items():
                ordered = sorted(values)
                lo = ordered.index(values[i])+1
                hi = lo+values.count(values[i])-1
                assert w == D(16+lo+hi-n-1)/128
        assert study.tilt(weights, None) == weights
    actual = study.tilt(weights, {i: i+1 for i in weights})
    assert (min(actual.values()), max(actual.values())) == (D(9)/128, D(23)/128)
    with pytest.raises(ValueError):
        study.tilt(weights, {})


def test_trailing_count_uses_only_qualified_positive_observations_in_last_twenty():
    tape = daily(80)
    scores = study.rank_counts(tape)
    for i, (day, entries) in enumerate(tape):
        if i < 19:
            assert scores[day] is None
        else:
            prior = Counter(s for _, e in tape[i-19:i+1] for s, flag in e if flag == 1)
            assert scores[day] == {s: prior[s] for s, flag in entries if flag == 1}
    assert dict(list(scores.items())[:30]) == study.rank_counts(tape[:30])
    with pytest.raises(ValueError, match="unordered"):
        study.rank_counts(tape[:2]*2)


def test_restarts_keep_the_lookback_without_retaining_old_candidates(monkeypatch):
    tape = daily(60+240)
    tape[0] = (FIRST, [("z", 1)])
    tape[60] = (tape[60][0], [(s, 1) for s in "abcdefgiz"])
    tags = {d: dict.fromkeys((s for s, _ in entries), "one") for d, entries in tape}
    monkeypatch.setattr(study, "industries", lambda con, t, cur: {d: cur[d] for d, _ in t})
    results = []
    monkeypatch.setattr(
        study.paired, "advance", lambda c, m, f, s, p, b, i: results.append(p[60, 0]),
    )
    steps = study.Study()
    market = (SimpleNamespace(industries=tags),)
    days = list(tags)
    for left, right in [(0, 60), (60, 300)]:
        steps.advance(None, market, None, {}, tape, days[left:right], left)
    steps.advance(None, market, None, {}, tape[60:], days[60:], 0)
    info = steps.design()
    assert info["continuous"]["warmup"] == 19 and info["recent"]["warmup"] == 0
    assert "z" in results[1][days[60]]["trend"] and "z" not in results[2][days[60]]["trend"]
    assert results[2][days[60]]["persistent"] != results[2][days[60]]["trend"]
    for p in results[1].values():
        assert p["trend"] == p["industry"] and p["persistent"] == p["both"]


def test_account_and_measurement_are_isolated():
    states = study.experiment.accounts(None, study.ARMS)
    assert len(states) == 960 == len({id(s.book) for s in states.values()})
    for (_, _, _, mode), state in states.items():
        assert isinstance(state.book, study.paired.Deferred) == mode.startswith("defer")
        assert state.book.settings["cash_reserve_rate"] == 0
    with pytest.raises(ValueError):
        study.experiment.accounts(None, ("trend",)*4)
