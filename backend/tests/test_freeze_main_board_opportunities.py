from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from scripts.research import freeze_main_board_opportunities as frozen

FIRST = frozen.candidate.Candidate("600000.SH", "bank", D(".1"), D(".02"), D("1.1"), D(".1"))
SECOND = replace(FIRST, symbol="600001.SH", momentum=None, z=None)


def sample():
    groups = dict.fromkeys(frozen.candidate.ARMS, ())
    groups["old"] = (FIRST, SECOND)
    groups["low"] = (SECOND, FIRST)
    groups["sector"] = (FIRST,)
    return groups


def test_compression_preserves_order_and_null_values_without_copying_prices():
    rows, ranks = frozen.pack(sample())
    assert rows == [
        ("600000.SH", "bank", 1, D("1.1")), ("600001.SH", "bank", None, None),
    ]
    assert ranks["old"] == [0, 1] and ranks["low"] == [1, 0] and ranks["sector"] == [0]
    assert frozen.pack(dict(reversed(list(sample().items())))) == (rows, ranks)


@pytest.mark.parametrize("change", [
    {"low": (replace(FIRST, industry="other"),)}, {"old": (FIRST, FIRST)}, {"other": ()},
    {"low": (replace(FIRST, momentum=D("-0.1")),)},
    {"low": tuple(replace(FIRST, symbol=f"{600000+i}.SH") for i in range(25))},
])
def test_refuse_changed_identity_duplicate_rank_and_excess_members(change):
    with pytest.raises(ValueError):
        frozen.pack(sample() | change)


def test_recheck_market_and_original_eligibility_after_ranking(monkeypatch):
    d = date(2026, 12, 21)
    scope = frozen.paired.ranks.scope
    ref = frozen.paired.ref
    anchor = dict(control_sha256="control", rated=2, removed={}, eligible_sha256="old")
    monkeypatch.setattr(frozen.replay, "prepare_market", lambda *a: None)
    monkeypatch.setattr(frozen.replay, "control_digest", lambda *a: "control")
    monkeypatch.setattr(scope, "catalog", lambda con: Row(sha256=frozen.paired.ranks.CATALOG))
    monkeypatch.setattr(scope, "verify_days", lambda *a: None)
    monkeypatch.setattr(ref, "build_history", lambda *a, **kw: None)
    monkeypatch.setattr(ref, "period_days", lambda *a: [None]*ref.TRAIN+[d])
    proof = anchor.copy()
    monkeypatch.setattr(frozen.candidate, "opportunities", lambda *a: ({d: sample()}, proof))
    args = (None, "recent", None, anchor, [], [d], [])
    assert frozen.segment(*args)[1] == [(d, *frozen.pack(sample()))]
    for key, value in (("rated", 3), ("removed", {"new": 1}), ("eligible_sha256", "new")):
        proof = anchor | {key: value}
        with pytest.raises(ValueError, match="unverified"):
            frozen.segment(*args)
    proof = anchor.copy()
    values = iter(["control", "changed"])
    monkeypatch.setattr(frozen.replay, "control_digest", lambda *a: next(values))
    with pytest.raises(ValueError, match="unverified"):
        frozen.segment(*args)
