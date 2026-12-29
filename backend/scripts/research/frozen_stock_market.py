"""A bounded, in-process view of the same verified history for many stock accounts.

Every symbol is fully decoded through batched_inputs. No historical bars are
selected by future holdings. No order, status decision or result is cached.
"""

import sys
from array import array
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from itertools import batched
from types import MappingProxyType, SimpleNamespace

from app.backtest.stock_grid import StockSessionGrid
from scripts.research import replay_dynamic_stock_pool as replay
from scripts.research.stock_replay_batches import ExecutionQuote, batched_inputs
from scripts.research.stock_status_audit import (
    ADJACENT_SCENARIO_VERSION,
    BAND_RULE_VERSION,
    STATUS_POLICY,
    StatusAudit,
)

# Eight uint32 columns per symbol/session plus a byte of flags.
OPEN, CLOSE, UPPER, LOWER, STATE, STORED, ADJACENT, INDUSTRY = range(8)
WIDTH = 8
QUOTED, HALTED, INFERRED = 1, 2, 4
LAYOUT = "stock_session_grid_v1"


class _Codes:
    """Code zero is absent. Retain Decimal scale and signed zero in the key."""

    def __init__(self):
        self.lookup = {None: 0}
        self.values = [None]

    def encode(self, key, value):
        code = self.lookup.get(key)
        if code is None:
            code = len(self.values)
            if code >= 2**32:
                raise ValueError("stock code table overflow")
            self.lookup[key] = code
            self.values.append(value)
        return code

    def price(self, value):
        return self.encode(None if value is None else ("price", str(value)), value)

    def band(self, item):
        if item is None:
            return 0
        kind, high, low = item
        return self.encode((kind, str(high), str(low)), item)


@dataclass(frozen=True, slots=True)
class _Series:
    values: memoryview
    flags: bytes
    calendar: tuple
    marks: tuple
    suspended: tuple
    incomplete: tuple
    conflicts: tuple
    events: tuple
    quoted: int
    adjacent: int


def _pack(symbol, days, inputs, inferred, codes):
    values, flags = array("I"), bytearray()
    if values.itemsize != 4:
        raise ValueError("stock grid requires 32-bit codes")
    quoted = adjacent = 0
    marks, events, suspended, calendar = [], [], [], []
    incomplete, conflicts = [], []
    policy = inputs.audit
    for d in days:
        key = symbol, d
        bar = inputs.quotes.get(key)
        flag = 0
        if bar is not None:
            if key in inputs.marks:
                raise ValueError("mark overlaps a quote")
            values.extend((
                codes.price(bar.open), codes.price(bar.close),
                codes.price(bar.limit_up), codes.price(bar.limit_down),
            ))
            flag = QUOTED | (HALTED if bar.is_suspended else 0)
            quoted += 1
        else:
            values.extend((0, 0, 0, 0))
            if key in inputs.marks:
                mark = inputs.marks[key]
                if not mark.is_suspended or mark.open != mark.close:
                    raise ValueError("invalid frozen mark")
                frozen = ExecutionQuote(symbol, d, mark.open, mark.close, True, None, None)
                marks.append((key, frozen))
        state = policy.status.get(key)
        if state is not None:
            calendar.append(d)
            if key in policy.incomplete:
                incomplete.append(key)
            if key in policy.treatment_conflicts:
                conflicts.append(key)
        if key in inferred.adjacent_keys:
            flag |= INFERRED
            adjacent += 1
        industry = inputs.industries[d].get(symbol)
        values.extend((
            codes.encode(state, state),
            codes.band(policy.bands.get(key)),
            codes.band(inferred.bands.get(key)),
            codes.encode(industry, industry),
        ))
        flags.append(flag)
        if key in inputs.suspended_days:
            suspended.append(key)
        if symbol in inputs.events.get(d, {}):
            events.append((d, inputs.events[d][symbol]))
    if calendar != inputs.calendar[symbol]:
        raise ValueError("status and execution dates differ")
    return _Series(
        memoryview(values.tobytes()).cast("I"), bytes(flags), tuple(calendar),
        tuple(marks), tuple(suspended), tuple(incomplete), tuple(conflicts),
        tuple(events), quoted, adjacent,
    )


class _Subset(Mapping):
    """Read-only keyed access. Iteration is for independent parity checks only."""

    def __init__(self, book, members, column):
        self.book, self.members, self.column = book, members, column

    def __getitem__(self, key):
        s, d = key
        series = self.members[s]
        i = self.book.offsets[d]
        cells = series.values
        start = i*WIDTH
        codes = self.book.values
        if self.column == OPEN:
            if not series.flags[i] & QUOTED:
                raise KeyError(key)
            return ExecutionQuote(
                s, d, codes[cells[start+OPEN]], codes[cells[start+CLOSE]],
                bool(series.flags[i] & HALTED),
                codes[cells[start+UPPER]], codes[cells[start+LOWER]],
            )
        value = cells[start+self.column]
        if not value:
            raise KeyError(key)
        return codes[value]

    def __iter__(self):
        for s, series in self.members.items():
            if self.column == OPEN:
                for d, flag in zip(self.book.days, series.flags, strict=True):
                    if flag & QUOTED:
                        yield s, d
            else:
                for d in series.calendar:
                    yield s, d

    def __len__(self):
        return sum(
            r.quoted if self.column == OPEN else len(r.calendar) for r in self.members.values()
        )


class _Origins:
    def __init__(self, offsets, members):
        self.offsets, self.members = offsets, members

    def __contains__(self, key):
        symbol, d = key
        return bool(self.members[symbol].flags[self.offsets[d]] & INFERRED)


class _Industry(Mapping):
    def __init__(self, values, members, offset):
        self.values, self.members, self.cell = values, members, offset*WIDTH+INDUSTRY

    def __getitem__(self, symbol):
        code = self.members[symbol].values[self.cell]
        if not code:
            raise KeyError(symbol)
        return self.values[code]

    def __iter__(self):
        return (s for s in self.members if self.members[s].values[self.cell])

    def __len__(self):
        return sum(1 for _ in self)


class _Policy(StatusAudit):
    """Only the original check/report methods, never a new status inference."""

    def __init__(self, book, members, grid, slippage_bps, *, adjacent):
        self.grid = grid
        self.status = _Subset(book, members, STATE)
        self.bands = _Subset(book, members, ADJACENT if adjacent else STORED)
        self.slippage = slippage_bps / Decimal(10000)
        self.provisional_keys = frozenset()
        self.incomplete = frozenset(k for r in members.values() for k in r.incomplete)
        # Only membership is used by conflict_activity. The reclassification
        # path, which requires the original full observations, stays sealed.
        self.treatment_conflicts = frozenset(k for r in members.values() for k in r.conflicts)
        self.adjacent_keys = _Origins(book.offsets, members) if adjacent else frozenset()
        self.evidence = dict(
            layout=LAYOUT, universe_sha256=book.fingerprint,
            member_symbols_sha256=replay.digest(sorted(members)),
            member_count=len(members), security_days=len(self.status),
            band_rule_version=BAND_RULE_VERSION, status_policy=STATUS_POLICY,
            scenario_policy=ADJACENT_SCENARIO_VERSION if adjacent else "stored",
            adjacent_references=sum(r.adjacent for r in members.values()) if adjacent else 0,
        )

    def _sealed(self, *args, **kwargs):
        raise ValueError("stock grid is sealed after exact-day and adjacent verification")

    with_tiered_status = with_adjacent_closes = with_checked_conflicts = _sealed


def _chunk(con, group, days, slippage, codes):
    inputs, inferred = batched_inputs(
        con, [SimpleNamespace(symbol=s) for s in group], days, slippage, len(group),
    )
    if inputs.audit.provisional_keys or inferred.provisional_keys:
        raise ValueError("provisional stock audit cannot be packed")
    stored = {s: _pack(s, days, inputs, inferred, codes) for s in group}
    if (
        sum(r.quoted for r in stored.values()) != len(inputs.quotes)
        or sum(len(r.marks) for r in stored.values()) != len(inputs.marks)
        or sum(len(r.suspended) for r in stored.values()) != len(inputs.suspended_days)
        or sum(len(r.incomplete) for r in stored.values()) != len(inputs.audit.incomplete)
        or sum(len(r.conflicts) for r in stored.values()) != len(inputs.audit.treatment_conflicts)
        or sum(len(r.events) for r in stored.values()) != sum(map(len, inputs.events.values()))
        or sum(r.adjacent for r in stored.values()) != len(inferred.adjacent_keys)
    ):
        raise ValueError("incomplete packed stock records")
    contents = sha256()
    for s, series in stored.items():
        contents.update(series.values.cast("B"))
        contents.update(series.flags)
        contents.update(replay.digest((
            s, series.events, series.marks, series.suspended, series.incomplete, series.conflicts,
        )).encode())
    return stored, dict(
        encoded_sha256=contents.hexdigest(),
        members_sha256=replay.digest(group), count=len(group),
        stored=inputs.audit.evidence, adjacent=inferred.evidence,
    )


@dataclass(frozen=True, slots=True)
class FrozenStockMarket:
    days: tuple
    offsets: Mapping
    series: Mapping
    values: tuple
    evidence: dict
    fingerprint: str

    @classmethod
    def load(cls, con, symbols, days, slippage_bps, *, size=64, progress=None):
        ordered = sorted(set(symbols))
        if not ordered or not days or days != sorted(set(days)) or not 1 <= size <= 64:
            raise ValueError("incomplete stock grid or unsafe batch size")
        codes = _Codes()
        series, batches = {}, []
        for group in batched(ordered, size, strict=False):
            items, proof = _chunk(con, group, days, slippage_bps, codes)
            series.update(items)
            batches.append(proof)
            if progress:
                progress(len(series), len(ordered))
        evidence = dict(
            layout=LAYOUT, symbols_sha256=replay.digest(ordered), symbols=len(ordered),
            days_sha256=replay.digest(days), sessions=len(days), batches=batches,
            byteorder=sys.byteorder, codebook_sha256=replay.digest(codes.values),
            quotes=sum(r.quoted for r in series.values()), codes=len(codes.values),
            packed_bytes=sum(r.values.nbytes + len(r.flags) for r in series.values()),
        )
        return cls(
            tuple(days), MappingProxyType({d: i for i, d in enumerate(days)}),
            MappingProxyType(series), tuple(codes.values), evidence, replay.digest(evidence),
        )

    def inputs(self, signals, days, slippage_bps):
        symbols = sorted({s.symbol for s in signals})
        if not symbols or tuple(days) != self.days or not set(symbols) <= self.series.keys():
            raise ValueError("stock grid does not cover this account")
        members = MappingProxyType({s: self.series[s] for s in symbols})
        events = defaultdict(dict)
        for s, series in members.items():
            for d, event in series.events:
                events[d][s] = event
        quotes = _Subset(self, members, OPEN)
        marks = MappingProxyType(dict(item for r in members.values() for item in r.marks))
        grid = StockSessionGrid(
            self.days, {s: r.calendar for s, r in members.items()}, quotes, marks,
        )
        stored = _Policy(self, members, grid, slippage_bps, adjacent=False)
        adjacent = _Policy(self, members, grid, slippage_bps, adjacent=True)
        return replay.ReplayInputs(
            quotes, grid.calendar, marks, dict(events),
            {d: _Industry(self.values, members, i) for i, d in enumerate(self.days)},
            stored, frozenset(key for r in members.values() for key in r.suspended), grid,
        ), adjacent
