"""Perturb the same two rank slots in both arms. Never choose a winning cutoff."""

from dataclasses import replace
from decimal import Decimal
from itertools import combinations

from app.strategies import MultiFactorStrategy
from scripts.research import (
    compare_stock_rejection_factors as study,
    compare_stock_risk_filters as ref,
)
from scripts.research.dynamic_stock_universe import SelectionPath, rank_day

PAIRS = tuple(combinations(range(19, 23), 2))
SCENARIOS = (*study.SCENARIOS, "frictionless")


def names(pair):
    suffix = "" if pair == (19, 20) else f"_{pair[0]}_{pair[1]}"
    return "plain" + suffix, "omit_volume_stability_20" + suffix


CONTROLS = {names(p)[1]: names(p)[0] for p in PAIRS}


def move_boundary(ranking, pair):
    if pair not in PAIRS or len(ranking.ranked) < 22:
        raise ValueError("need two distinct boundary ranks and at least 22 names")
    ranked = ranking.ranked
    selected = tuple(ranked[i - 1] for i in pair)
    rest = tuple(ranked[i - 1] for i in range(19, 23) if i not in pair)
    return replace(ranking, ranked=ranked[:18] + selected + rest + ranked[22:])


def boundary_paths(con, windows, decisions):
    """Vary ranks 19 to 22 on rejected dates only, under full and zero stability weights."""
    strategy = MultiFactorStrategy(top_n=20, allowed_security_types={"stock"})
    paths = {name: SelectionPath() for pair in PAIRS for name in names(pair)}
    for window, info in zip(windows, decisions, strict=True):
        fallback = study.rejected(info)
        if fallback and window.specs != ref.BALANCED:
            raise ValueError("unexpected fallback specification")
        for day in window.dates:
            original = rank_day(con, window.specs, day, strategy)
            if not fallback:
                for path in paths.values():
                    ref.append_targets(strategy, path, original)
                continue
            specs = [
                replace(s, weight=Decimal(0)) if s.factor_name == "volume_stability_20" else s
                for s in window.specs
            ]
            omitted = rank_day(con, specs, day, strategy)
            if original.scores.keys() != omitted.scores.keys():
                raise ValueError("ablation changed the eligible pool")
            for pair in PAIRS:
                for name, ranking in zip(names(pair), (original, omitted), strict=True):
                    ref.append_targets(
                        strategy, paths[name], move_boundary(ranking, pair), scale=study.SCALE,
                    )
    return paths, {}


if __name__ == "__main__":
    study.main(boundary_paths, controls=CONTROLS, scenarios=SCENARIOS)
