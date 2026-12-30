"""Rebuild the grouped rank and its coverage control from the full, dated liquid pool."""

from collections import Counter
from datetime import date
from types import MappingProxyType
from typing import NamedTuple

from app.strategies import income_multifactor as model
from scripts.research import (
    lake_market,
    main_board_price_queues as stocks,
    mixed_policy_panel as reference,
)
from scripts.research.mixed_candidate_queue import Pick

NAME = "income_grouped"
CONTROL = "income_complete"
SCHEDULED = "income_grouped_periodic"
VERSION = "grouped_17_asof_v1"
digest = stocks.digest


class FactorDay(NamedTuple):
    day: date
    ranked: tuple[Pick, ...]
    control: tuple[Pick, ...]
    groups: tuple[model.Rank, ...]
    inputs_sha256: str
    eligible: int
    complete: int
    excluded: tuple[tuple[str, int], ...]


def decide(day, candidates, inputs, factors):
    pool, _ = stocks._pool(candidates)
    if inputs.keys() != factors.keys() or not pool.keys() <= factors.keys():
        raise ValueError("missing or unmatched full-pool factor observations")
    companies = []
    for s, row in pool.items():
        f, data = factors[s], inputs[s]
        if (
            f.momentum_20 != row.momentum_20
            or f.momentum_60 != row.momentum_60
            or f.liquidity_20 != row.liquidity
            or f.volatility_20 != row.volatility
            or f.volume_stability_20 != data.volume_stability_20
            or (data.annual_cash is None) != (row.yield_score is None)
        ):
            raise ValueError("factors and original stock panel disagree")
        companies.append(model.Company(s, row.industry, data.close, data.annual_cash, f))
    result = model.rank(companies)

    def picks(ranks):
        return tuple(
            Pick(r.symbol, pool[r.symbol].industry, pool[r.symbol].z, "income") for r in ranks
        )

    ranked = result.shortlist()
    control = result.shortlist(control=True)
    names = {p.symbol for p in (*ranked, *control)}
    return FactorDay(
        day,
        picks(ranked),
        picks(control),
        tuple(r for r in result.ranked if r.symbol in names),
        digest([(c.symbol, c.industry, c.close, c.annual_cash, c.factors) for c in companies]),
        result.eligible,
        len(result.ranked),
        tuple(sorted(result.excluded.items())),
    )


def evidence(daily):
    counts, missing = Counter(), Counter()
    if not daily or list(daily) != sorted(daily):
        raise ValueError("missing or misordered factor calendar")
    for day, row in daily.items():
        if (
            row.day != day
            or row.complete + sum(n for _, n in row.excluded) != row.eligible
            or not 0 <= row.complete <= row.eligible
        ):
            raise ValueError("incomplete factor coverage evidence")
        ranks = {r.symbol: r for r in row.groups}
        if len(ranks) != len(row.groups) or set(ranks) != {
            p.symbol for p in (*row.ranked, *row.control)
        }:
            raise ValueError("missing rank for a shortlisted stock")
        for key, seq in (("ranked", row.ranked), ("control", row.control)):
            if (
                len(seq) > min(16, row.complete)
                or len(set(p.symbol for p in seq)) != len(seq)
                or any(p.source != "income" or not ranks[p.symbol].positive_trend for p in seq)
            ):
                raise ValueError("ineligible factor target")
            counts[key] += len(seq)
            counts[key + "_empty_days"] += not seq
        counts.update(eligible=row.eligible, complete=row.complete)
        counts["different_lists"] += row.ranked != row.control
        counts["different_members"] += set(row.ranked) != set(row.control)
        missing.update(dict(row.excluded))
    return dict(
        version=VERSION,
        sessions=len(daily),
        counts=dict(counts),
        excluded=dict(missing),
        inputs_sha256=digest([(d, v.inputs_sha256) for d, v in daily.items()]),
        signal_sha256=digest(list(daily.values())),
        groups_sha256=digest(model.GROUPS),
        source=reference.SOURCE,
    )


def prepare(history, *, progress=None):
    """No fit or future labels. Discard the full cross-section after each decision."""
    if lake_market._active.get() != 131:
        raise ValueError("requires the frozen factor snapshot")
    daily = {}

    def observe(day, candidates, inputs, trends, factors):
        daily[day] = decide(day, candidates, inputs, factors)

    proof = stocks.panel.stream(
        history,
        observe,
        selection_inputs=True,
        full_factors=True,
        progress=progress,
    )
    if (
        digest(proof) != reference.SOURCE
        or list(daily) != history.days[-stocks.panel.venue.SAMPLE :]
    ):
        raise ValueError("input universe or calendar changed while ranking stocks")
    return MappingProxyType(daily), evidence(daily)
