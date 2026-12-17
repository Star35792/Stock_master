"""Order-state machine: pure transition rules for the OMS.

The six states and their legal transitions are shared by the simulated and live
order paths so a broker swap never changes order-lifecycle semantics. All
functions are pure and carry no database dependency.
"""

from typing import Final

ORDER_STATUS_CREATED: Final = "created"
ORDER_STATUS_SUBMITTED: Final = "submitted"
ORDER_STATUS_PARTIAL_FILLED: Final = "partial_filled"
ORDER_STATUS_FILLED: Final = "filled"
ORDER_STATUS_CANCELLED: Final = "cancelled"
ORDER_STATUS_REJECTED: Final = "rejected"

ORDER_STATUSES: Final = (
    ORDER_STATUS_CREATED,
    ORDER_STATUS_SUBMITTED,
    ORDER_STATUS_PARTIAL_FILLED,
    ORDER_STATUS_FILLED,
    ORDER_STATUS_CANCELLED,
    ORDER_STATUS_REJECTED,
)

TERMINAL_ORDER_STATUSES: Final = frozenset(
    {
        ORDER_STATUS_FILLED,
        ORDER_STATUS_CANCELLED,
        ORDER_STATUS_REJECTED,
    }
)

# Non-terminal states from which a cancel is still meaningful.
CANCELLABLE_ORDER_STATUSES: Final = frozenset(
    {
        ORDER_STATUS_CREATED,
        ORDER_STATUS_SUBMITTED,
        ORDER_STATUS_PARTIAL_FILLED,
    }
)

_ALLOWED_TRANSITIONS: Final = {
    ORDER_STATUS_CREATED: frozenset(
        {ORDER_STATUS_SUBMITTED, ORDER_STATUS_CANCELLED, ORDER_STATUS_REJECTED}
    ),
    ORDER_STATUS_SUBMITTED: frozenset(
        {
            ORDER_STATUS_PARTIAL_FILLED,
            ORDER_STATUS_FILLED,
            ORDER_STATUS_CANCELLED,
            ORDER_STATUS_REJECTED,
        }
    ),
    ORDER_STATUS_PARTIAL_FILLED: frozenset(
        {
            ORDER_STATUS_PARTIAL_FILLED,
            ORDER_STATUS_FILLED,
            ORDER_STATUS_CANCELLED,
            ORDER_STATUS_REJECTED,
        }
    ),
    ORDER_STATUS_FILLED: frozenset(),
    ORDER_STATUS_CANCELLED: frozenset(),
    ORDER_STATUS_REJECTED: frozenset(),
}


class OrderStateError(ValueError):
    """Raised when an order-state transition is illegal."""


def is_terminal(status: str) -> bool:
    return status in TERMINAL_ORDER_STATUSES


def can_transition(from_status: str, to_status: str) -> bool:
    if from_status not in ORDER_STATUSES:
        raise OrderStateError(f"unknown order status: {from_status!r}")
    if to_status not in ORDER_STATUSES:
        raise OrderStateError(f"unknown order status: {to_status!r}")
    return to_status in _ALLOWED_TRANSITIONS[from_status]


def assert_transition(from_status: str, to_status: str) -> None:
    if not can_transition(from_status, to_status):
        raise OrderStateError(
            f"illegal order transition: {from_status} -> {to_status}"
        )


def assert_cancellable(status: str) -> None:
    if status not in CANCELLABLE_ORDER_STATUSES:
        raise OrderStateError(f"order in state {status!r} cannot be cancelled")
