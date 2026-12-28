"""Keep every stock's full calendar and all price checks with bounded decoding batches."""

from collections import ChainMap, Counter, defaultdict
from copy import copy
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from itertools import batched
from typing import ClassVar

from scripts.research import replay_dynamic_stock_pool as replay
from scripts.research.stock_status_audit import ADJACENT_SCENARIO_VERSION, BAND_RULE_VERSION


@dataclass(frozen=True, slots=True)
class ExecutionQuote:
    """Inputs consumed after OHLCV validation, settlement and band preparation."""

    symbol: str
    trade_date: date
    open: Decimal
    close: Decimal
    is_suspended: bool
    limit_up: Decimal | None
    limit_down: Decimal | None
    security_type: ClassVar[str] = "stock"
    adjust_type: ClassVar[str] = "none"


class _ReplayValues:
    """Share immutable values within one load, including the original Decimal scale."""

    def __init__(self, limit=65536):
        self.limit = limit
        self.prices = {}
        self.bands = {}
        self.states = {}
        self.history = {}

    def _share(self, cache, key, value):
        if len(cache) < self.limit:
            return cache.setdefault(key, value)
        return cache.get(key, value)

    def price(self, value):
        # Ordinary Decimal equality merges 1, 1.00 and signed zeros. The
        # canonical string retains every digit, exponent and original sign.
        if value is None:
            return None
        return self._share(self.prices, str(value), value)

    def policy(self, stored, adjacent):
        # The two checks use identical status observations. Only their bands differ.
        for k, state in stored.status.items():
            stored.status[k] = self._share(self.states, state, state)
        for history in stored.status_history.values():
            for i, item in enumerate(history):
                history[i] = self._share(self.history, item, item)
        for policy in (stored, adjacent):
            for k, band in policy.bands.items():
                kind, up, down = band
                key = kind, str(up), str(down)
                policy.bands[k] = self._share(self.bands, key, band)


def _merge_policies(policies, symbols, *, adjacent):
    """Keep original policy.check/report. The source summaries remain per batch."""
    combined = copy(policies[0])
    for attr in ("status", "bands", "status_history", "treatment_conflicts"):
        setattr(combined, attr, ChainMap(*(getattr(p, attr) for p in policies)))
    for attr in ("stored_limit_keys", "adjacent_keys", "provisional_keys", "incomplete"):
        setattr(combined, attr, frozenset().union(*(getattr(p, attr) for p in policies)))
    entries = [
        dict(symbols_sha256=replay.digest(group), size=len(group), evidence=p.evidence)
        for group, p in zip(symbols, policies, strict=True)
    ]
    if any(p.provisional_keys or p.evidence.get("band_rule_version") != BAND_RULE_VERSION
           for p in policies):
        raise ValueError("unexpected batch policy")
    summary = dict(
        layout="symbol_batches_v1", batches=entries, batches_sha256=replay.digest(entries),
        security_days=sum(len(p.status) for p in policies),
        band_rule_version=BAND_RULE_VERSION,
    )
    for name in ("states", "bands", "source_rows"):
        counts = Counter()
        for p in policies:
            counts.update(p.evidence[name])
        summary[name] = dict(counts)
    if adjacent:
        summary.update(
            scenario_policy=ADJACENT_SCENARIO_VERSION,
            adjacent_references=len(combined.adjacent_keys),
        )
    combined.evidence = summary
    return combined


def batched_inputs(con, signals, days, slippage_bps, size):
    """Decode whole symbol histories. No thinning of dates, states or pending orders.

    Each policy is frozen **before** projecting quotes to fields used by this
    engine. Merge industry membership and actions before the single ledger run.
    """
    if not signals or size <= 0 or not days or days != sorted(set(days)):
        raise ValueError("invalid batch inputs")
    by_symbol = {s.symbol: s for s in signals}
    symbols = sorted(by_symbol)
    names = {s: s for s in symbols}
    dates = {d: d for d in days}
    chunks = list(batched(symbols, size, strict=False))
    quotes, calendar, marks = {}, {}, {}
    suspended = set()
    events = defaultdict(dict)
    industries = {d: {} for d in days}
    stored, inferred = [], []
    pool = _ReplayValues()
    for group in chunks:
        inputs = replay.market_inputs(
            con, [by_symbol[s] for s in group], days,
            exclude_suspended=True, defer_action_checks=True,
            audit_slippage_bps=slippage_bps,
        )
        if set(inputs.calendar) != set(group) or inputs.audit is None:
            raise ValueError("incomplete batch calendar or audit")
        stored.append(inputs.audit)
        inferred.append(inputs.audit.with_adjacent_closes(inputs.quotes, inputs.events, days))
        pool.policy(stored[-1], inferred[-1])
        for (s, d), bar in inputs.quotes.items():
            if (
                bar.symbol != s or bar.trade_date != d or bar.adjust_type != "none"
                or bar.security_type != "stock" or s not in inputs.calendar
            ):
                raise ValueError("unexpected stock quote")
            symbol, day = names[s], dates[d]
            quotes[symbol, day] = ExecutionQuote(
                symbol, day, pool.price(bar.open), pool.price(bar.close), bar.is_suspended,
                pool.price(bar.limit_up), pool.price(bar.limit_down),
            )
        calendar.update(inputs.calendar)
        marks.update(inputs.marks)
        suspended.update(inputs.suspended_days)
        for dest, source in ((industries, inputs.industries), (events, inputs.events)):
            for d, mapping in source.items():
                if not mapping.keys() <= inputs.calendar.keys() or dest[d].keys() & mapping.keys():
                    raise ValueError("unexpected cross-batch observation")
                dest[d].update(mapping)
        del inputs
    del pool
    return (
        replay.ReplayInputs(
            quotes, calendar, marks, events, industries,
            _merge_policies(stored, chunks, adjacent=False), frozenset(suspended),
        ),
        _merge_policies(inferred, chunks, adjacent=True),
    )
