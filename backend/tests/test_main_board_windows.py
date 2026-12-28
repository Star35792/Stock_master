from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from scripts.research import replay_main_board_windows as study

BASE = date(2017, 11, 20)
DAYS = [BASE+timedelta(days=i) for i in range(2210)]
TAPE = [(d, [(str(k), int(i % 3 == 0)) for k in range(i % 6, 10)]) for i, d in enumerate(DAYS)]


def sample(net, cost, risk):
    return dict(
        final=50000+net, total=D(net)/50000, costs={"friction": cost}, drawdown=-D(risk)/100,
        exposure=D("0.13"), mean_budget=D("0.25"), trades=cost,
    )


def test_cost_decomposition_is_paired_before_medians_and_never_deducts_impact_twice():
    left = [sample(0, 5+k, 4) for k in (0, 10, 90)]
    right = [sample(k, 5, r) for k, r in ((100, 3), (0, 3), (10, 5))]
    result = study.contrast(left, right, [0, 1, 2])
    assert result["net"] == result["savings"] == result["fewer_trades"] == 10
    assert result["residual"] == -10
    assert result["higher"] == 2 and result["safer"] == 2 and result["both"] == 1
    assert result["after"]["p90"] == D(".05") and result["before"]["worst"] == D(".04")
    assert study.contrast(left, right, []) == {"n": 0}


def test_invalid_accounts_and_intersection_do_not_silently_improve_the_tail():
    group = {k: [sample(6, 5, i+1) for i in range(60)] for k in study.RULES}
    group["fast"][-1] = {"blocked": "no fills"}
    group["slow_half"][0] = {"blocked": "unresolved"}
    group["fast_half"][1] = {"blocked": "unresolved"}
    item = study.scenario(group)
    assert item["rules"]["fast"]["no_fills"] == 1 and item["rules"]["slow"]["worst"] == D(".60")
    compare = item["comparisons"]["frequency"]
    assert compare["paired"]["n"] == 59 and compare["common"]["n"] == 57
    assert compare["paired"]["after"]["worst"] == D(".59")
    assert compare["common"]["both"] == 0
    group["fast"].pop()
    with pytest.raises(ValueError, match="incomplete"):
        study.scenario(group)


def test_window_boundaries_keep_phase_and_late_starts(monkeypatch):
    observed = []
    keys = [(clock, i, "trend", "base") for clock in (20, 60) for i in range(60)]

    def factory(catalog):
        def create():
            state = Row(days=[], chosen={})

            def record(con, market, block, targets, facts):
                state.days.extend(block)
                state.chosen.update(targets)

            state.step = record
            return state
        return {k: create() for k in keys}

    def validate(days, states, latest):
        start = 50+len(observed)*240
        assert days == DAYS[start:start+240]
        assert (latest is not None) == (len(observed) == 8)
        for (clock, i, arm, _), state in states.items():
            assert state.days == days
            expected = {}
            chosen = ()
            for day, entries in TAPE[start+i:start+240:clock]:
                chosen = study.paired.ranks.select(entries, chosen)
                expected[day] = study.paired.ranks.allocate(entries, chosen)[arm]
            assert state.chosen == expected
        observed.append(start)
        return {}

    monkeypatch.setattr(study, "states_for", factory)
    monkeypatch.setattr(study, "outcomes", validate)
    monkeypatch.setattr(study, "verify_window", lambda *_: None)
    replay = study.Windows(TAPE, [None]*9, {"old": 1})
    for stop in (600, 1200, 1560, 1970, 2210):
        replay.process(None, None, None, DAYS[replay.elapsed:stop], None)
    assert observed == list(range(50, 2210, 240)) and not replay.active


def test_recheck_includes_blocked_accounts_and_compares_both_orders_and_trades():
    days = DAYS[-240:]
    record = {"blocked": "no fills"}
    states, anchor = {}, {}
    for k in study.states_for(None):
        states[k] = Row(
            outcome=lambda *_: record.copy(), book=Row(orders=[], trades=[]),
        )
        anchor[k] = record
    out = study.outcomes(days, states, anchor)
    assert out["prior_rows"] == 960 and out["scenarios"]["base"]["rules"]["slow"]["no_fills"] == 60
    item = dict(
        **{k: str(out[k]) for k in ("start", "end", "calendar_sha256", "trend_sha256")},
        outcomes=960, number=9, sessions=240,
        scenarios={k: {"trend": row["rules"]["slow"]} for k, row in out["scenarios"].items()},
    )
    study.verify_window(item, out, 9)
    with pytest.raises(ValueError, match="trend account"):
        study.verify_window(item | {"trend_sha256": "unknown"}, out, 9)
    key = 60, 11, "trend", "stress"
    bad = anchor | {key: {"blocked": "another reason"}}
    with pytest.raises(ValueError, match="changed recent"):
        study.outcomes(days, states, bad)
    for name in ("orders", "trades"):
        bucket = getattr(states[key].book, name)
        bucket.append(Row(decision=days[11], signal_date=days[11]))
        with pytest.raises(ValueError, match="first orders"):
            study.outcomes(days, states, anchor)
        bucket.clear()
