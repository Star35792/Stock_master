from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import pytest

from scripts.research import (
    compare_stock_breadth_schedules as study,
    compare_stock_rotation as clocks,
    stock_rotation as rotation,
    validate_stock_continuity as ledger,
    validate_stock_schedule as schedule,
)

D = Decimal
DAYS = [date(2017, 11, 20) + timedelta(days=i) for i in range(2210)]
CONFIG = dict(top_n=20, signal_lag=1, rebalance_interval=20)


def test_schedule_threshold_is_inclusive_and_rejection_dominates():
    assert study.budgets(True, 1, 2) == dict(
        reject30=D(1), full=D(1), fixed65=D("0.65"), wide30=D("0.3"), linear=D("0.65"),
    )
    for n in range(4):
        row = study.budgets(False, n, 3)
        assert row.pop("full") == 1
        assert set(row.values()) == {D("0.3")}
    assert study.budgets(True, 1, 3)["wide30"] == 1
    assert study.budgets(True, 1, 3)["linear"] == D("0.76666667")
    assert study.budgets(True, 2, 3)["linear"] == D("0.53333333")
    assert study.budgets(True, 0, 3)["linear"] == 1
    assert study.budgets(True, 3, 3)["linear"] == D("0.30")
    for args in ((False, 0, 0), (True, 2, 1), (1, 0, 1), (True, -1, 4), (False, 0, -1)):
        with pytest.raises(ValueError, match="breadth"):
            study.budgets(*args)


@pytest.fixture(scope="module")
def data():
    def listed(i):
        return tuple(f"{(i+j)%3000:06d}.SH" for j in range(40))
    names = {i: listed(100*i) for i in range(8)}
    splits = [0, 600, 1200, 1560, 1980, 2210]
    ranks, blocks = {}, {}
    for a, b in zip(splits, splits[1:], strict=False):
        block = blocks[a] = dict(offset=a, breadth=[], training={})
        for i in range(a, b):
            f = i - i % 60 + i % 20
            assert f >= a
            gate = (f // 60) % 2 == 0
            block["training"][f-a] = dict(
                train_end=DAYS[f]-timedelta(days=1), secondary="pass" if gate else "exit",
            )
            block["breadth"].append((DAYS[i], i % 3, 3))
            ranks[f, i] = schedule.Ranking(
                names[(i//20) % 4], names[4], names[5], names[6+i//20%2][:20],
                gate, i % 11 == 0,
            )
    return blocks, ranks


def test_all_fits_and_targets_use_the_same_causal_clock(data):
    blocks, ranks = data
    grid = study.observations(DAYS, blocks, ranks)
    assert len({r["refit"] for r in grid.values()}) == 740
    for i in range(1970, 1980):
        assert grid[DAYS[i]]["refit"] == DAYS[i-40]
    assert grid[DAYS[1980]]["refit"] == DAYS[1980]
    assert all(r["cutoff"] < r["refit"] <= d for d, r in grid.items())
    for p in range(20):
        d = DAYS[p::20]
        assert len(d) == (111 if p < 10 else 110)
        assert (d[-1] == DAYS[-1]) == (p == 9)
        assert len({grid[day]["refit"] for day in d}) == 37
    assert len(study.EDGES) == len(set(study.EDGES)) == 17


@pytest.mark.parametrize("p", [0, 9, 10, 19])
def test_each_budget_keeps_reference_targets_and_all_zero_exits(data, p):
    blocks, ranks = data
    grid = study.observations(DAYS, blocks, ranks)
    paths, windows = study.paths(DAYS, CONFIG, ranks, grid, p)
    full, expected, _ = rotation.path(DAYS, CONFIG, ranks, "sync", p)
    assert windows == expected and [d for w in windows for d in w.days] == DAYS
    assert paths["style_full"].signals == full.signals
    assert paths["style_reject30"].signals == rotation.with_common_budget(
        full, DAYS, ranks, p,
    ).signals
    assert tuple(paths) == study.ACCOUNTS
    for group in study.GROUPS:
        base = paths[group+"_reject30"]
        reference = ledger.positive_baskets(base)
        if group == "baseline":
            for i in range(p, len(DAYS), 20):
                assert reference[DAYS[i]] == schedule.choose(
                    ranks[schedule.anchor(p, i), i], "baseline",
                )[0]
        for rule in study.RULES:
            path = paths[f"{group}_{rule}"]
            baskets = ledger.positive_baskets(path)
            assert list(baskets) == DAYS[p::20]
            assert [s for s in path.signals if not s.target_weight] == [
                s for s in base.signals if not s.target_weight
            ]
            for d, basket in baskets.items():
                assert basket.keys() == reference[d].keys()
                assert sum(basket.values()) == grid[d]["amounts"][rule]
                assert len(set(basket.values())) == 1


def test_bad_training_boundaries_and_cross_section_abort(data):
    blocks, ranks = data
    training = dict(blocks[1980]["training"])
    training[0] = dict(training[0], train_end=DAYS[1980])
    with pytest.raises(ValueError, match="stale"):
        study.observations(DAYS, {**blocks, 1980: dict(blocks[1980], training=training)}, ranks)
    with pytest.raises(ValueError, match="missing synchronous"):
        study.observations(DAYS, blocks, {k: v for k, v in ranks.items() if k != (1930, 1970)})
    with pytest.raises(ValueError, match="inconsistent"):
        study.observations(DAYS, blocks, {
            **ranks, (0, 20): replace(ranks[0, 20], gate=False),
        })
    with pytest.raises(ValueError, match="duplicate"):
        study.observations(DAYS, {**blocks, -1: blocks[0]}, ranks)
    with pytest.raises(ValueError, match="incomplete"):
        study.observations(DAYS, {k: v for k, v in blocks.items() if k != 1980}, ranks)


def test_later_observation_does_not_change_an_earlier_order(data):
    blocks, ranks = data
    grid = study.observations(DAYS, blocks, ranks)
    earlier = study.paths(DAYS, CONFIG, ranks, grid, 0)[0]["style_linear"]
    last = DAYS[2200]
    changed = {**grid, last: dict(grid[last], amounts=study.budgets(True, 3, 3))}
    later = study.paths(DAYS, CONFIG, ranks, changed, 0)[0]["style_linear"]
    assert earlier.signals != later.signals
    assert [s for s in earlier.signals if s.signal_date < last] == [
        s for s in later.signals if s.signal_date < last
    ]
    with pytest.raises(ValueError, match="execution"):
        study.paths(DAYS, {**CONFIG, "signal_lag": 0}, ranks, grid, 0)


def test_shared_clock_runner_rejects_duplicate_names(monkeypatch, data):
    blocks, ranks = data
    variants, windows = study.paths(
        DAYS, CONFIG, ranks, study.observations(DAYS, blocks, ranks), 0,
    )
    mock = {"adjacent": {"blocked": "no fills", "status_audit": {}}}
    monkeypatch.setattr(clocks.portfolios, "evaluate_budgets", lambda *a, **kw: {"x": mock})
    group = ({"x": variants["baseline_full"]}, windows, {})
    with pytest.raises(ValueError, match="duplicate account"):
        clocks.evaluate_groups(
            None, DAYS, {}, 0, [group, group], [], full=False, on_progress=None,
        )
