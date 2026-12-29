"""Point lookup over a fully validated, frozen research tape."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from types import MappingProxyType
from typing import Any


@dataclass(frozen=True, slots=True)
class StockSessionGrid:
    """No held position, order, signal or cash is shared by two replays.

    The caller validates all bars when building the tape. A flat name without
    a pending order cannot generate a fill, payment or mark today. On its first
    order the current quote is read before its first possible position.
    """

    days: tuple[date, ...]
    calendar: Mapping[str, tuple[date, ...]]
    quotes: Mapping[tuple[str, date], Any]
    marks: Mapping[tuple[str, date], Any]

    def __post_init__(self):
        if not self.days or self.days != tuple(sorted(set(self.days))) or not self.calendar:
            raise ValueError("invalid stock grid")
        union = set()
        for dates in set(self.calendar.values()):
            if not dates or dates != tuple(sorted(set(dates))):
                raise ValueError("invalid stock calendar")
            union.update(dates)
        # A suspended session can still have a quote or a frozen mark.
        # Match the original engine's union of calendars and bars.
        for d in set(self.days) - union:
            if any((s, d) in self.quotes or (s, d) in self.marks for s in self.calendar):
                union.add(d)
        if tuple(sorted(union)) != self.days:
            raise ValueError("stock grid session mismatch")
        object.__setattr__(self, "calendar", MappingProxyType(dict(self.calendar)))

    def session(self, day: date, symbols: set[str]) -> dict[str, Any]:
        bars = {}
        for symbol in symbols:
            key = symbol, day
            bar = self.quotes.get(key)
            mark = self.marks.get(key)
            if bar is not None and mark is not None:
                raise ValueError("duplicate quote and mark")
            if bar is None:
                bar = mark
            if bar is None:
                continue
            if (
                bar.symbol != symbol or bar.trade_date != day or bar.adjust_type != "none"
                or bar.security_type != "stock" or (mark is not None and not mark.is_suspended)
            ):
                raise ValueError("unexpected stock grid quote")
            bars[symbol] = bar
        return bars
