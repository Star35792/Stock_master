from datetime import date, timedelta

import pytest

from scripts.research import (
    challenge_small_stock_ties as ties,
    challenge_small_stock_turnover as turn,
    small_stock_account as small,
)

DAY = date(2023, 7, 6)
NAMES = [f"{600001+i}.SH" for i in range(16)]


def test_permutation_registration_and_hash_inputs_are_frozen():
    registered = ties.arms(0) | ties.arms(1)
    assert list(registered) == ["s0f", "s0r", "s1f", "s1r", "s2f", "s2r", "s3f", "s3r"]
    assert not ties.arms(0).keys() & ties.arms(1).keys()
    for invalid in (-1, 2, True):
        with pytest.raises(ValueError):
            ties.arms(invalid)
    for invalid in (True, False, 1.0, 4):
        with pytest.raises(ValueError):
            ties.Permuted(small.Costs("base"), None, seed=invalid, reverse=False)
    earlier = registered["s0f"](small.Costs("base"), None)
    later = registered["s0r"](small.Costs("stress"), None)
    expected = [NAMES[i-1] for i in (8, 1, 2, 7, 3, 6, 5, 4)]
    assert sorted(NAMES[:8], key=earlier.tie_key(DAY)) == expected
    assert sorted(NAMES[:8], key=later.tie_key(DAY), reverse=later.reverse) == expected[::-1]
    assert sorted(NAMES[:8], key=earlier.tie_key(DAY+timedelta(days=1))) != expected
    assert earlier.history is not later.history and earlier.positions is not later.positions
    assert turn.Buffered(small.Costs("base"), None).tie_key(DAY) is None


def test_permutations_only_break_ties_not_membership_or_prior_counts():
    today = set(NAMES[:8])
    previous = set(NAMES[8:])
    old = set(NAMES[7:15])
    retained = set(NAMES[8:14])
    args = today, [old, previous], dict.fromkeys(retained, 100), previous

    def pick(name):
        b = ties.arms(0)[name](small.Costs("base"), None)
        selected, extra, lost = turn.select(*args, b.reverse, tie=b.tie_key(DAY))
        assert extra == retained and selected-lost == selected
        assert selected | lost == today | retained
        return selected-retained

    assert pick("s0f") == {NAMES[7], NAMES[0]}
    assert pick("s0r") == {NAMES[7], NAMES[3]}
    assert turn.select(*args)[0]-retained == {NAMES[7], NAMES[0]}
    assert turn.select(*args, True)[0]-retained == {NAMES[7], NAMES[6]}


def test_delayed_unsold_names_also_get_a_bounded_deterministic_order():
    history = [set(NAMES[8:])]
    current = set(NAMES[:8])
    entered = set(NAMES[:6])
    prior = history[0]
    positions = dict.fromkeys(prior | entered, 100)
    groups = []
    for factory in ties.arms(1).values():
        b = factory(small.Costs("base"), None)
        selected, extra, lost = turn.select(
            current, history, positions, prior, b.reverse, tie=b.tie_key(DAY),
        )
        assert entered <= selected and len(extra) == 2 and lost == current-entered
        groups.append(extra)
    assert not groups[0] & groups[1] and not groups[2] & groups[3]
