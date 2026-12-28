"""Opt-in corporate actions for dated research accounts. No broker, price or DB access."""

from collections import defaultdict
from collections.abc import Iterable, Mapping, MutableMapping, Sequence
from dataclasses import KW_ONLY, dataclass
from datetime import date
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal, Inexact, localcontext
from typing import Literal

VERSION = "cash_share_actions_v1"
ZERO = Decimal()
CENT = Decimal("0.01")
Kind = Literal["split", "consolidation", "exchange", "cash_out", "control_change"]
Bound = Literal["strict", "floor", "ceil"]


class UnresolvedAction(ValueError):
    """This account cannot be certified. Never write off or liquidate an unknown claim."""


def _text(value: str) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _amount(value: Decimal) -> bool:
    return isinstance(value, Decimal) and value.is_finite() and value >= 0


def _quantity(value: int) -> bool:
    return type(value) is int and value >= 0


@dataclass(frozen=True, slots=True)
class ShareAction:
    """Final terms for one account and one record close. Ratio is new units per old unit.

    Dates refer to the first applicable openings. Record and cash payment are closes.
    Known date refers to the economic terms. Delivery dates never authorize early orders.
    """

    event_id: str
    symbol: str
    kind: Kind
    record_date: date
    effective_date: date
    known_date: date
    source: str
    _: KW_ONLY
    successor: str | None = None
    ratio: Decimal = ZERO
    credit_date: date | None = None
    tradable_date: date | None = None
    cash_per_share: Decimal = ZERO
    payment_date: date | None = None
    fraction_rule: Literal["confirm", "round_up", "largest_remainder"] = "confirm"
    election: Literal["mandatory", "confirmed", "unknown"] = "unknown"
    election_source: str | None = None

    def __post_init__(self) -> None:
        if (
            not all(_text(x) for x in (self.event_id, self.source, self.symbol))
            or not all(type(d) is date for d in (
                self.record_date, self.effective_date, self.known_date,
            ))
            or self.record_date >= self.effective_date
            or not _amount(self.ratio) or not _amount(self.cash_per_share)
            or self.kind not in ("split", "consolidation", "exchange", "cash_out", "control_change")
            or self.fraction_rule not in ("confirm", "round_up", "largest_remainder")
            or self.election not in ("mandatory", "confirmed", "unknown")
        ):
            raise ValueError("invalid terms or provenance")
        if self.kind == "exchange":
            if not _text(self.successor) or self.successor == self.symbol or not self.ratio:
                raise ValueError("missing exchange consideration")
        elif self.successor is not None:
            raise ValueError("unexpected successor")
        if (
            (self.kind == "split" and self.ratio <= 1)
            or (self.kind == "consolidation" and not 0 < self.ratio < 1)
            or (self.kind == "cash_out" and not self.cash_per_share)
            or (self.kind in ("cash_out", "control_change") and self.ratio)
            or (self.kind not in ("cash_out", "exchange") and self.cash_per_share)
        ):
            raise ValueError("inconsistent corporate action")
        if self.ratio:
            if (
                type(self.credit_date) is not date or type(self.tradable_date) is not date
                or not self.effective_date <= self.credit_date <= self.tradable_date
            ):
                raise ValueError("missing share delivery chronology")
        elif self.credit_date is not None or self.tradable_date is not None:
            raise ValueError("unexpected share delivery")
        if self.cash_per_share:
            if type(self.payment_date) is not date or self.payment_date < self.effective_date:
                raise ValueError("missing cash payment date")
        elif self.payment_date is not None:
            raise ValueError("unexpected cash payment")

    @property
    def symbols(self) -> frozenset[str]:
        return frozenset((self.symbol, self.successor or self.symbol))


@dataclass(frozen=True, slots=True)
class Allocation:
    """Evidence for this particular account, never a market-wide average."""

    event_id: str
    eligible: int
    quantity: int
    known_date: date
    source: str


@dataclass(frozen=True, slots=True)
class Conversion:
    """Cash is a claim, not buying power. Cost is total historical inventory cost, not tax basis."""

    event_id: str
    old_symbol: str
    eligible: int
    symbol: str | None
    theoretical: Decimal
    quantity: int
    cash: Decimal
    cost: Decimal | None
    retired_cost: Decimal | None
    estimated: Bound
    evidence: str


def _units(
    action: ShareAction, eligible: int, theoretical: Decimal, day: date,
    allocation: Allocation | None, bound: Bound,
) -> tuple[int, Bound, str]:
    lo = int(theoretical.to_integral_value(ROUND_FLOOR))
    hi = int(theoretical.to_integral_value(ROUND_CEILING))
    if allocation is not None:
        if (
            allocation.event_id != action.event_id or allocation.eligible != eligible
            or not _quantity(allocation.eligible) or not _quantity(allocation.quantity)
            or type(allocation.known_date) is not date
            or not action.record_date <= allocation.known_date <= day
            or not _text(allocation.source) or allocation.quantity not in (lo, hi)
            or (action.fraction_rule == "round_up" and allocation.quantity != hi)
            or bound != "strict"
        ):
            raise UnresolvedAction("invalid, late or conflicting account allocation")
        return allocation.quantity, "strict", allocation.source
    if lo == hi or action.fraction_rule == "round_up":
        return hi, "strict", action.source
    if action.fraction_rule == "largest_remainder" and bound in ("floor", "ceil"):
        return lo if bound == "floor" else hi, bound, action.source
    raise UnresolvedAction(f"unconfirmed fractional allocation for {action.event_id}")


def resolve(
    action: ShareAction, quantity: int, *, day: date, cost: Decimal | None = None,
    allocation: Allocation | None = None, bound: Bound = "strict",
    cash_basis: Decimal | None = None,
) -> Conversion:
    """Convert the entire record-close balance once. Never invent cash for a fractional unit."""
    if (
        not _quantity(quantity) or (cost is not None and not _amount(cost))
        or (not quantity and cost) or type(day) is not date
        or bound not in ("strict", "floor", "ceil")
    ):
        raise ValueError("invalid inventory, date or scenario")
    if day != action.effective_date or action.known_date > day:
        raise UnresolvedAction("terms unavailable at effective open")
    if quantity and action.kind in ("exchange", "cash_out") and (
        action.election == "unknown"
        or (action.election == "confirmed" and not _text(action.election_source))
    ):
        raise UnresolvedAction("unknown shareholder election")
    if cash_basis is not None and (
        cost is None or not _amount(cash_basis) or cash_basis > cost
        or not (action.ratio and action.cash_per_share)
    ):
        raise ValueError("invalid cost split")
    with localcontext() as ctx:
        ctx.traps[Inexact] = True
        units = quantity * (Decimal(1) if action.kind == "control_change" else action.ratio)
        claim = quantity * action.cash_per_share
    shares, estimated, evidence = _units(action, quantity, units, day, allocation, bound)
    if shares and claim and cost is not None and cash_basis is None:
        raise UnresolvedAction("unverified mixed consideration cost allocation")
    retired = None if cost is None else (cash_basis or ZERO) if shares else cost
    return Conversion(
        action.event_id, action.symbol, quantity,
        None if action.kind == "cash_out" else action.successor or action.symbol,
        units, shares, claim.quantize(CENT, ROUND_HALF_UP),
        None if cost is None else cost-retired, retired, estimated, evidence,
    )


@dataclass(frozen=True, slots=True)
class Opening:
    converted: tuple[Conversion, ...]
    credited: tuple[Conversion, ...]
    invalidate: frozenset[str]
    frozen: tuple[tuple[str, int], ...]

    def cancel_stale(self, *books: MutableMapping) -> None:
        """Clear symbol-keyed orders, retries and deferred targets before any fill."""
        for book in books:
            for symbol in self.invalidate:
                book.pop(symbol, None)

    def sellable(self, symbol: str, held: int) -> int:
        """This is a ceiling. The caller still applies T+1, suspension and access checks."""
        locked = dict(self.frozen).get(symbol, 0)
        if not _quantity(held) or held < locked:
            raise UnresolvedAction("missing frozen shares")
        return held-locked


class ActionLedger:
    """Advance one research account in exchange-session order, before opening and after fills.

    Terms come from the caller's verified market projection. No order, cash balance or tax
    lot is owned by this ledger. Repeated phases and ambiguous chains fail without posting.
    """

    def __init__(
        self, actions: Iterable[ShareAction], sessions: Sequence[date], *,
        allocations: Iterable[Allocation] = (), bound: Bound = "strict",
    ) -> None:
        self._days = tuple(sessions)
        if (
            not self._days or not all(type(d) is date for d in self._days)
            or self._days != tuple(sorted(set(self._days)))
            or bound not in ("strict", "floor", "ceil")
        ):
            raise ValueError("invalid calendar or scenario")
        self._bound = bound
        self._actions: dict[str, ShareAction] = {}
        self._allocations: dict[str, Allocation] = {}
        self._recorded: dict[str, int] = {}
        self._conversions: dict[str, Conversion] = {}
        self._retired: set[str] = set()
        self._index = 0
        self._opening: Opening | None = None
        seen = set()
        for a in actions:
            key = (a.symbol, a.record_date)
            if key in seen or a.event_id in self._actions:
                raise ValueError("duplicate or conflicting action")
            days = (a.effective_date, a.credit_date, a.tradable_date, a.payment_date)
            if a.record_date not in self._days or any(
                d is not None and d <= self._days[-1] and d not in self._days for d in days
            ):
                raise ValueError("missing action session")
            self._actions[a.event_id] = a
            seen.add(key)
        for item in allocations:
            if item.event_id not in self._actions or item.event_id in self._allocations:
                raise ValueError("duplicate or unbound allocation")
            self._allocations[item.event_id] = item

    def _check(self, day: date, *, at_open: bool) -> None:
        if (
            self._index >= len(self._days) or day != self._days[self._index]
            or at_open != (self._opening is None)
        ):
            raise ValueError("repeated, skipped or out-of-order action phase")

    def _pending_records(self, day: date, quantities: Mapping[str, int]) -> set[str]:
        """No transfer ledger is available between entitlement and conversion."""
        pending = set()
        for event_id, a in self._actions.items():
            if a.kind != "control_change" and a.record_date < day < a.effective_date:
                if quantities.get(a.symbol, 0) != self._recorded[event_id]:
                    raise UnresolvedAction("balance changed between record and conversion")
                pending.add(a.symbol)
        return pending

    def open(
        self, day: date, quantities: MutableMapping[str, int], *,
        ended: Iterable[str], pending_tax: Iterable[str],
    ) -> Opening:
        """Atomically replace old inventory with receivables, then post due share credits."""
        self._check(day, at_open=True)
        retired = self._retired | set(ended)
        unresolved = set(pending_tax)
        updated = dict(quantities)
        if not all(_quantity(v) for v in updated.values()):
            raise ValueError("invalid inventory")
        converted, credited = {}, []
        pending = self._pending_records(day, updated)
        invalidate, involved = set(), pending.copy()
        frozen = defaultdict(int)
        for event_id, item in self._conversions.items():
            a = self._actions[event_id]
            if item.quantity and a.tradable_date and day <= a.tradable_date:
                involved.add(item.symbol)
        for event_id, a in self._actions.items():
            if day != a.effective_date or a.kind == "control_change":
                continue
            eligible = self._recorded[event_id]
            if a.symbols & involved or updated.get(a.symbol, 0) != eligible:
                raise UnresolvedAction("overlapping action or balance changed since record")
            if eligible and a.symbol in unresolved:
                raise UnresolvedAction("unsettled dividend tax or lot migration")
            item = resolve(
                a, eligible, day=day, allocation=self._allocations.get(event_id), bound=self._bound,
            )
            involved.update(a.symbols)
            invalidate.update(a.symbols)
            if a.kind in ("exchange", "cash_out"):
                retired.add(a.symbol)
            if eligible:
                updated[a.symbol] = 0
                converted[event_id] = item

        claims = self._conversions | converted
        for event_id, item in claims.items():
            a = self._actions[event_id]
            if not item.quantity:
                continue
            if a.credit_date == day:
                if item.symbol in pending:
                    raise UnresolvedAction("share delivery overlaps another record balance")
                updated[item.symbol] = updated.get(item.symbol, 0) + item.quantity
                invalidate.add(item.symbol)
                credited.append(item)
            if a.credit_date <= day < a.tradable_date:
                frozen[item.symbol] += item.quantity
            if day <= a.credit_date and item.symbol in retired:
                raise UnresolvedAction("successor not live at delivery")
        if any(updated.get(s, 0) for s in retired):
            raise UnresolvedAction("listing ended without a verified inventory conversion")
        for s, q in frozen.items():
            if updated.get(s, 0) < q:
                raise UnresolvedAction("missing locked inventory")
        step = Opening(
            tuple(converted.values()), tuple(credited), frozenset(invalidate | retired),
            tuple(sorted(frozen.items())),
        )
        quantities.update(updated)
        self._conversions, self._retired, self._opening = claims, retired, step
        return step

    def close(self, day: date, quantities: Mapping[str, int]) -> Decimal:
        """Snapshot record-close eligibility. Return cash for this close only, never an open."""
        self._check(day, at_open=False)
        if not all(_quantity(v) for v in quantities.values()) or any(
            quantities.get(s, 0) for s in self._retired
        ):
            raise UnresolvedAction("invalid close inventory or retired code reopened")
        self._pending_records(day, quantities)
        for symbol, locked in self._opening.frozen:
            if quantities.get(symbol, 0) < locked:
                raise UnresolvedAction("premature sale of registered shares")
        for event_id, a in self._actions.items():
            if day == a.record_date:
                self._recorded[event_id] = quantities.get(a.symbol, 0)
        paid = sum((
            item.cash for k, item in self._conversions.items()
            if self._actions[k].payment_date == day
        ), ZERO)
        self._index += 1
        self._opening = None
        return paid

    def receivables(
        self, day: date, marks: Mapping[tuple[str, date], Decimal],
    ) -> Decimal:
        """End-of-day claims not yet included in cash or the position book."""
        if self._opening is not None or not self._index or self._days[self._index-1] != day:
            raise ValueError("mark only the latest settled close")
        total = ZERO
        for k, item in self._conversions.items():
            a = self._actions[k]
            if item.cash and day < a.payment_date:
                total += item.cash
            if item.quantity and day < a.credit_date:
                price = marks.get((item.symbol, day))
                if not _amount(price) or not price:
                    raise UnresolvedAction("missing contemporaneous share claim mark")
                total += item.quantity*price
        return total
