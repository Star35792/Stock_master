from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from scripts.research import small_etf_controls as c


def history():
    days = [c.m.MATCHED+timedelta(days=i) for i in range(841)]
    weights = {
        d: (D(i)/10000, D(".60")-D(i)/10000, D(".15")) for i, d in enumerate(days)
    }
    return c.book.Tape(days, days, {}, [], [], "base"), weights


def test_same_first_weights_and_no_future_allocation_in_static_or_hold():
    t, w = history()
    plans = {n: c.schedule(t, w, 7, n) for n in c.CORE}
    first = plans["dynamic"].signals[:3]
    assert all(p.signals[:3] == first for p in plans.values())
    assert all(s.signal_date == t.days[7] for s in first)
    assert plans["slow"].signals[3:6] == plans["dynamic"].signals[9:12]
    assert plans["static_slow"].signals[3:6] == plans["static"].signals[9:12]
    assert [s.target_weight for s in plans["static"].signals[3:6]] == list(w[t.days[7]])
    assert plans["dynamic"].signals[3].target_weight == w[t.days[27]][0]
    assert len(plans["hold"].signals) == 3
    for i in range(8, len(t.days)):
        w[t.days[i]] = c.m.FIXED["equal"]
    assert c.schedule(t, w, 7, "static") == plans["static"]
    assert c.schedule(t, w, 7, "static_slow") == plans["static_slow"]
    assert c.schedule(t, w, 7, "dynamic").signals[:3] == first
    assert c.schedule(t, w, 7, "dynamic").signals[3:6] != plans["dynamic"].signals[3:6]


def test_leave_excluded_weight_in_cash_and_cover_late_starts():
    t, w = history()
    for n, k in c.EXCLUDE.items():
        p = c.schedule(t, w, 1, n)
        for i, s in enumerate(p.signals):
            assert s.target_weight == (0 if i % 3 == k else w[s.signal_date][i % 3])
    b = c.schedule(t, w, 1, c.BOND)
    assert [s.target_weight for s in b.signals[:3]] == [0, D(".75"), 0]
    for i in range(60):
        for n in c.CORE:
            assert c.active(t.days, i, n)[0] == t.days[i]
    for n, i in [(c.BOND, 20), (c.STATIC, 60), ("slow", -1), ("other", 1)]:
        with pytest.raises(ValueError, match="unregistered"):
            c.schedule(t, w, i, n)


def test_fresh_periods_use_complete_756_day_intervals_with_terminal_cutoff():
    t, _ = history()
    pairs = c.fresh_periods(SimpleNamespace(days=t.days), t.days[0])
    assert pairs[0] == (t.days[0], t.days[755])
    assert pairs[-1] == (t.days[-756], t.days[-1])
    assert len(pairs) == len(set(pairs)) == 6
    assert [t.days.index(d) for d, _ in pairs] == [0, 20, 40, 60, 80, 85]
