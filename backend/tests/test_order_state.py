import pytest

from app.trade.order_state import (
    OrderStateError,
    assert_cancellable,
    assert_transition,
    can_transition,
    is_terminal,
)


def test_legal_transitions() -> None:
    assert can_transition("created", "submitted")
    assert can_transition("created", "cancelled")
    assert can_transition("created", "rejected")
    assert can_transition("submitted", "partial_filled")
    assert can_transition("submitted", "filled")
    assert can_transition("submitted", "cancelled")
    assert can_transition("submitted", "rejected")
    assert can_transition("partial_filled", "partial_filled")
    assert can_transition("partial_filled", "filled")
    assert can_transition("partial_filled", "cancelled")
    assert can_transition("partial_filled", "rejected")


def test_terminal_states_allow_no_transition() -> None:
    for status in ("filled", "cancelled", "rejected"):
        for target in ("created", "submitted", "partial_filled", "filled", "cancelled", "rejected"):
            assert can_transition(status, target) is False


def test_illegal_transition_raises() -> None:
    with pytest.raises(OrderStateError, match="filled -> cancelled"):
        assert_transition("filled", "cancelled")
    with pytest.raises(OrderStateError, match="created -> filled"):
        assert_transition("created", "filled")
    with pytest.raises(OrderStateError, match="submitted -> created"):
        assert_transition("submitted", "created")


def test_unknown_status_raises() -> None:
    with pytest.raises(OrderStateError):
        can_transition("bogus", "filled")
    with pytest.raises(OrderStateError):
        can_transition("created", "bogus")


def test_is_terminal() -> None:
    assert is_terminal("filled") and is_terminal("cancelled") and is_terminal("rejected")
    assert not is_terminal("created")
    assert not is_terminal("submitted")
    assert not is_terminal("partial_filled")


def test_assert_cancellable() -> None:
    for status in ("created", "submitted", "partial_filled"):
        assert_cancellable(status)
    for status in ("filled", "cancelled", "rejected"):
        with pytest.raises(OrderStateError):
            assert_cancellable(status)
