"""One-day, one-shot sell conditions for research. No routing, acceptance or fills."""

from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from app.market.cash_trading import MAX_ORDER, CashInstrument, quantity_rejection
from app.utils.trading_session import SHANGHAI

VERSION = "cash_fixed_sell_condition_v1"
Window = tuple[datetime, datetime]
Touch = Literal["possible", "not_reached", "unknown", "invalidated"]
Phase = Literal["watching", "triggered", "requested", "expired", "invalidated", "rejected"]


def _time(at):
    if type(at) is not datetime or at.utcoffset() is None:
        raise ValueError("an aware event time is required")
    return at.astimezone(SHANGHAI)


def _flags(*flags):
    if any(type(v) is not bool for v in flags):
        raise ValueError("explicit boolean evidence required")


def _price(asset, price):
    if not isinstance(asset, CashInstrument) or not asset.valid_price(price):
        raise ValueError("missing or off-tick price")


def daily_touch(
    asset: CashInstrument, *, trigger: Decimal, low: Decimal | None,
    active_before_open: bool, suspended: bool, invalidated: bool,
) -> Touch:
    """Post-close diagnostic only. A daily low cannot establish a monitored trade or fill."""
    _price(asset, trigger)
    _flags(active_before_open, suspended, invalidated)
    if invalidated:
        return "invalidated"
    if not active_before_open or suspended or low is None:
        return "unknown"
    _price(asset, low)
    return "possible" if low <= trigger else "not_reached"


@dataclass(frozen=True, slots=True)
class Condition:
    """Caller supplies verified trading date and applicable broker intervals [start, end)."""

    key: str
    asset: CashInstrument
    trade_date: date
    quantity: int
    trigger: Decimal
    limit: Decimal
    windows: tuple[Window, ...]

    def __post_init__(self):
        if (
            not isinstance(self.key, str) or not self.key.strip()
            or type(self.trade_date) is not date
            or type(self.quantity) is not int or not 0 < self.quantity <= MAX_ORDER
            or not isinstance(self.windows, tuple) or not self.windows
        ):
            raise ValueError("invalid condition or missing monitoring schedule")
        _price(self.asset, self.trigger)
        _price(self.asset, self.limit)
        previous = None
        for pair in self.windows:
            if not isinstance(pair, tuple) or len(pair) != 2:
                raise ValueError("expected a monitoring interval")
            start, end = map(_time, pair)
            if (
                start.date() != self.trade_date or end.date() != self.trade_date or start >= end
                or previous is not None and start < previous
            ):
                raise ValueError("inconsistent or overlapping monitoring intervals")
            previous = end

    def monitors(self, trade, received):
        return any(
            start <= trade <= received < end for start, end in self.windows
        )


@dataclass(frozen=True, slots=True)
class Quote:
    """One last-sale update, never a bar, indicative auction price, bid or ask."""

    symbol: str
    last: Decimal
    traded_at: datetime
    received_at: datetime
    trusted_latest: bool

    def __post_init__(self):
        _flags(self.trusted_latest)
        if _time(self.traded_at) > _time(self.received_at):
            raise ValueError("a quote cannot arrive before its trade")


@dataclass(frozen=True, slots=True)
class State:
    condition: Condition
    armed_at: datetime
    as_of: datetime
    phase: Phase = "watching"
    latest: Quote | None = None
    reason: str | None = None

    @property
    def terminal(self):
        return self.phase not in ("watching", "triggered")


@dataclass(frozen=True, slots=True)
class SellIntent:
    """Inert one-shot request. The condition key identifies retries of this same intent."""

    key: str
    asset: CashInstrument
    trade_date: date
    quantity: int
    limit: Decimal
    requested_at: datetime
    side: Literal["sell"] = field(default="sell", init=False)


def advance(state: State, *, at: datetime, suspended: bool, invalidated: bool) -> State:
    """Also call on a clock, halt or corporate action when there is no quote."""
    _flags(suspended, invalidated)
    if state.terminal:
        return state
    now = _time(at)
    if now < state.as_of:
        raise ValueError("out-of-order event clock")
    if now >= state.condition.windows[-1][1]:
        return replace(state, as_of=now, phase="expired", reason="end_of_monitoring")
    if invalidated or suspended:
        return replace(
            state, as_of=now, phase="invalidated",
            reason="action" if invalidated else "suspension",
        )
    return replace(state, as_of=now)


def arm(
    condition: Condition, *, at: datetime, held: int, sellable: int,
    suspended: bool, invalidated: bool,
) -> State:
    """Sellable must exclude today's buys, uncredited units, freezes and other reservations."""
    now = _time(at)
    if not isinstance(condition, Condition) or now.date() != condition.trade_date:
        raise ValueError("arm only for the current trading session")
    state = advance(
        State(condition, now, now), at=now, suspended=suspended, invalidated=invalidated,
    )
    reason = quantity_rejection("sell", condition.quantity, held=held, sellable=sellable)
    if reason and not state.terminal:
        return replace(state, phase="rejected", reason=reason)
    return state


def _eligible(state: State, quote: Quote) -> bool:
    c = state.condition
    if not isinstance(quote, Quote) or quote.symbol != c.asset.symbol:
        raise ValueError("unexpected quote identity")
    _price(c.asset, quote.last)
    return (
        quote.trusted_latest and state.armed_at < quote.traded_at
        and c.monitors(quote.traded_at, quote.received_at)
    )


def observe(state: State, quote: Quote, *, suspended: bool, invalidated: bool) -> State:
    """Only a fresh in-window last trade can trigger. The first trigger consumes the watch."""
    if not isinstance(quote, Quote) or quote.symbol != state.condition.asset.symbol:
        raise ValueError("unexpected quote identity")
    current = advance(
        state, at=quote.received_at, suspended=suspended, invalidated=invalidated,
    )
    if current.terminal or not _eligible(current, quote):
        return current
    previous = current.latest
    if previous is not None and quote.traded_at <= previous.traded_at:
        if quote.traded_at == previous.traded_at and quote.last != previous.last:
            raise ValueError("ambiguous last trade at the same timestamp")
        return current
    if current.phase == "triggered":
        return current
    if quote.last <= current.condition.trigger:
        return replace(current, latest=quote, phase="triggered")
    return replace(current, latest=quote)


def request(
    state: State, *, at: datetime, held: int, sellable: int,
    lower: Decimal | None, upper: Decimal | None, suspended: bool, invalidated: bool,
) -> tuple[State, SellIntent | None]:
    """Produce at most one limit request per state chain. Never chase a gap or assert a fill.

    Persist the returned state before consuming the intent. Cross-process idempotency and
    any acknowledgement or execution must be handled independently by the caller.
    """
    current = advance(state, at=at, suspended=suspended, invalidated=invalidated)
    if current.phase != "triggered":
        return current, None
    c, trade = current.condition, current.latest
    if (
        trade is None or not _eligible(current, trade) or trade.last > c.trigger
        or trade.received_at > current.as_of
    ):
        raise ValueError("missing trigger observation")
    reason = quantity_rejection("sell", c.quantity, held=held, sellable=sellable)
    if not c.monitors(trade.traded_at, current.as_of):
        reason = "trigger_window_closed"
    elif (
        not c.asset.valid_price(lower) or not c.asset.valid_price(upper)
        or lower >= upper or not lower <= trade.last <= upper
    ):
        reason = "unverified_band"
    elif not lower <= c.limit <= upper:
        reason = "limit_outside_band"
    if reason:
        return replace(current, phase="rejected", reason=reason), None
    intent = SellIntent(c.key, c.asset, c.trade_date, c.quantity, c.limit, current.as_of)
    return replace(current, phase="requested"), intent
