from dataclasses import dataclass
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace as NS

import pytest

from scripts.research import challenge_stock_rejection_boundary as trial
from scripts.research.compare_stock_factor_portfolios import COSTS, cost_terms
from scripts.research.continuous_stock_replay import FEE_RATES


@dataclass(frozen=True)
class Ranking:
    signal_date: date
    ranked: tuple
    scores: dict
    eligible_symbols: int = 30
    below_minimum_score_count: int = 0
    coverage_threshold: D = D(1)


def section(day, flip=False):
    ranked = tuple(f"S{i:02d}" for i in range(1, 31))
    if flip:
        ranked = ranked[::-1]
    return Ranking(day, ranked, {s: D(30-i) for i, s in enumerate(ranked)})


def test_all_six_pairs_are_matched_permutations_with_fixed_membership():
    source = section(date(2024, 1, 1))
    assert len(trial.CONTROLS) == len(set(trial.CONTROLS.values())) == 6
    assert trial.CONTROLS["omit_volume_stability_20"] == "plain"
    for pair in trial.PAIRS:
        current = trial.move_boundary(source, pair)
        assert current.ranked[:18] == source.ranked[:18]
        assert current.ranked[18:20] == tuple(f"S{i:02d}" for i in pair)
        assert current.ranked[22:] == source.ranked[22:]
        assert sorted(current.ranked) == sorted(source.ranked)
        assert current.scores is source.scores
    assert trial.move_boundary(source, (19, 20)) == source
    with pytest.raises(ValueError, match="boundary"):
        trial.move_boundary(source, (21, 21))


def test_perturbation_only_applies_to_rejection_and_exits_are_path_specific(monkeypatch):
    first, second = date(2026, 1, 1), date(2026, 2, 1)
    calls = []

    def rank(con, specs, day, strategy):
        weights = [s.weight for s in specs]
        calls.append((day, weights))
        return section(day, weights[-1] == 0)

    monkeypatch.setattr(trial, "rank_day", rank)
    windows = [NS(dates=[d], specs=trial.ref.BALANCED) for d in (first, second)]
    paths, _ = trial.boundary_paths(
        None, windows, [{"gate": "fallback_reduced30"}, {"gate": "pass"}],
    )
    assert calls == [(first, [1, 1, 1]), (first, [1, 1, 0]), (second, [1, 1, 1])]
    assert len(paths) == 12
    expected = set(section(second).ranked[:20])
    for path in paths.values():
        previous = {s.symbol for s in path.signals if s.signal_date == first}
        assert len(previous) == 20
        assert sum(s.target_weight for s in path.signals if s.signal_date == first) == D(".3")
        exits = {s.symbol for s in path.signals if s.signal_date == second and not s.target_weight}
        assert exits == previous - expected
        assert path.previous == expected


def test_only_explicit_frictionless_scenario_removes_every_cost_without_mutation():
    config = {"lot_size": 100, **dict.fromkeys(FEE_RATES, "1")}
    terms, tax = cost_terms(config, "frictionless")
    assert "frictionless" not in COSTS and not tax
    assert all(terms[k] == "0" and config[k] == "1" for k in FEE_RATES)
    assert terms["lot_size"] == 100
    assert cost_terms(config, "adjacent")[0] == config
    with pytest.raises(ValueError, match="reference"):
        trial.study.run([], scenarios=("frictionless",))
