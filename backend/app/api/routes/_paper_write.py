"""Serialize paper writes across sync request threads in the single API worker."""

from collections.abc import Callable
from functools import wraps
from threading import Lock

_paper_write_lock = Lock()


def serialize_paper_write[**P, T](route: Callable[P, T]) -> Callable[P, T]:
    # DuckDB snapshot isolation alone does not conflict a circuit write with
    # an account write. Cover all reads as well as the route's commit/rollback.
    @wraps(route)
    def serialized(*args: P.args, **kwargs: P.kwargs) -> T:
        with _paper_write_lock:
            return route(*args, **kwargs)

    return serialized
