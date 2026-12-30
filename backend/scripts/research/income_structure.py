"""Combine the original H shortlist with same-close, action-free structure observations."""

from dataclasses import dataclass
from types import MappingProxyType

from scripts.research import (
    income_retracement as rules,
    income_structure_panel as panel,
    replay_pure_stock as pure,
)

ARMS = rules.ARMS
policy = rules.policy
validate_proof = panel.validate_proof


@dataclass(frozen=True, slots=True)
class Menu(pure.Menu):
    # All four entry lists are subsets of H. The execution universe stays unchanged.
    structure: panel.StructureDay


def verify(menus, proof):
    panel.verify({d: menu.structure for d, menu in menus.items()}, proof, menus)


def combine(menus, observations):
    daily, proof = observations
    if not menus or list(daily) != list(menus):
        raise ValueError("different structure and stock calendars")
    combined = MappingProxyType(
        {d: Menu(m.day, m.old, m.close, m.previous, daily[d]) for d, m in menus.items()}
    )
    verify(combined, proof)
    return combined, proof


def prepare(history, menus):
    return combine(menus, panel.prepare(history, menus))
