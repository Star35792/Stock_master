from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as NS

import pytest

from scripts.research import compare_stock_rejection_actions as actions

DAYS = [date(2025, 1, 1) + timedelta(days=i * 20) for i in range(10)]
PASS, REJECT = "pass", "fallback_reduced30"


def simulate(monkeypatch, groups):
    rankings = {}
    windows, decisions = [], []
    for gate, series in groups:
        start = len(rankings)
        assert len(series) <= 3
        dates = DAYS[start:start + len(series)]
        windows.append(NS(config={"top_n": 1}, dates=dates, specs=actions.ref.BALANCED))
        decisions.append({"gate": gate})
        rankings.update(zip(dates, series, strict=True))

    def rank(con, specs, day, strategy):
        order = rankings[day]
        return NS(
            signal_date=day, ranked=order, eligible_symbols=len(order),
            scores={s: D(3 - i) for i, s in enumerate(order)},
            below_minimum_score_count=0, coverage_threshold=D(1),
        )

    monkeypatch.setattr(actions, "rank_day", rank)
    paths, diagnostics = actions.action_paths(None, windows, decisions)
    assert not diagnostics
    return {
        name: [(DAYS.index(s.signal_date), s.symbol, s.target_weight) for s in path.signals]
        for name, path in paths.items()
    }


def test_rejection_streak_fades_once_and_resumption_uses_own_exits(monkeypatch):
    paths = simulate(monkeypatch, [
        (PASS, ["ABC"]), (REJECT, ["BAC", "BCA", "CAB"]),
        (REJECT, ["CBA"]), (PASS, ["BCA"]),
    ])
    assert paths["exit"] == [(0, "A", 1), (1, "A", 0), (5, "B", 1)]
    assert paths["hold"] == [(0, "A", 1), (5, "A", 0), (5, "B", 1)]
    assert paths["fade"] == [
        (0, "A", 1), (1, "A", D(2) / 3), (2, "A", D(1) / 3), (3, "A", 0), (5, "B", 1),
    ]
    assert paths["reject_keep40"][1:4] == [(1, "A", D(".3")), (2, "A", 0), (2, "B", D(".3"))]
    assert paths["reject_keep40"][-1] == (5, "B", 1)
    assert paths["keep40"][-1] == (5, "C", 1)


def test_initial_rejection_and_incomplete_recovery_use_no_future_targets(monkeypatch):
    groups = [(REJECT, ["ABC"]), (PASS, ["BCA"]), (REJECT, ["ABC"])]
    prefix = simulate(monkeypatch, groups)
    resumed = simulate(monkeypatch, [*groups, (PASS, ["ACB"]), (REJECT, ["BCA"])])
    for name in prefix:
        assert prefix[name] == [x for x in resumed[name] if x[0] <= 2]
    for name in ("exit", "hold", "fade"):
        assert prefix[name][0] == (1, "B", 1)
    assert resumed["fade"][-3:] == [(3, "B", 0), (3, "A", 1), (4, "A", D(2) / 3)]


def test_only_rejections_keep_cash_without_an_accepted_signal(monkeypatch):
    paths = simulate(monkeypatch, [(REJECT, ["ABC", "CAB", "BCA"])])
    assert all(not paths[k] for k in ("exit", "hold", "fade"))
    assert paths["plain"][0] == (0, "A", D(".3"))
    with pytest.raises(ValueError, match="training outcome"):
        simulate(monkeypatch, [("error", ["ABC"])])
