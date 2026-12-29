"""Research scenarios only. Daily bars cannot prove a broker trigger or a fill."""

from collections import Counter
from datetime import date
from decimal import ROUND_FLOOR, Decimal as D
from hashlib import sha256
from typing import NamedTuple

from app.market.cash_conditional import daily_touch
from app.market.cash_trading import quantity_rejection
from scripts.research import mixed_cash_orders as orders, replay_mixed_sources as sources

VERSION = "mixed_daily_fixed_sell_v1"
RATE = D(".92")
MODES = {
    "old": "", "core": "", "old_limit": "limit", "core_limit": "limit",
    "old_next": "next", "core_next": "next",
}
NAMES = tuple(MODES)
COUNTS = (
    "positions", "new", "overlap", "action", "suspended", "unknown", "armed", "not_reached",
    "possible", "gap", "filled", "below", "missed", "attempts", "retry", "rejected",
)
ZERO = D()


def queues(rows, ids, funds):
    choices = sources.queues(rows, ids, funds)
    return {name: choices[name.split("_")[0]] for name in NAMES}


def threshold(symbol, anchor):
    asset = orders.asset(symbol)
    if not asset.valid_price(anchor):
        raise ValueError("unverified condition anchor")
    price = (anchor*RATE).quantize(asset.tick, ROUND_FLOOR)
    return price  # A sub-tick threshold rounds to zero and cannot be armed.


class Hit(NamedTuple):
    day: date
    trigger: D
    shares: int


def _evidence(market, s):
    """Auction supplies identity, dated limits and status only. Never infer a rebound from high."""
    auction, why = market.auction(s)
    if auction is None:
        return None, why
    bar = market.record(s)[0]
    asset = orders.asset(s)
    if (
        auction.instrument != asset or auction.day != market.day
        or auction.trusted is not True or auction.trading is not True or bar is None
        or not all(map(asset.valid_price, (
            auction.lower, auction.upper, auction.opening, bar.low, bar.close, bar.high,
        )))
        or auction.lower >= auction.upper
        or not auction.lower <= bar.low <= bar.close <= bar.high <= auction.upper
        or not bar.low <= auction.opening <= bar.high
    ):
        return None, "inconsistent_bar_or_band"
    return (auction, bar), why


class Book(sources.Book):
    """Keep old/core controls unchanged. Exit the complete prior-close balance only."""

    def _policy(self, name):
        if name not in NAMES:
            raise ValueError("unexpected fixed sell scenario")
        return MODES[name], "no_rebound"

    def _monitors(self, symbol):
        return True

    def __init__(self, setup, market, *, trace=False):
        self.mode, self._below_reason = self._policy(setup.name)
        super().__init__(setup, market, trace=trace)
        # Last close's units and fixed trigger. None waits for a genuine post-action close.
        self._watch = {}
        self._free = self.cash
        self._queued = {}
        self._counts = Counter(dict.fromkeys(COUNTS, 0))
        self._reasons = Counter()
        self._journal = sha256()
        self._examples = []

    def _note(self, day, symbol, hit, reason, *values):
        item = (day, symbol, *hit, reason, *values)
        self._journal.update(bytes.fromhex(sources.ledger.replay.digest(item)))
        if len(self._examples) < 4:
            self._examples.append(item)

    def _miss(self, day, s, hit, reason):
        self._counts["missed"] += 1
        self._reasons[reason] += 1
        self._note(day, s, hit, reason)

    def _delayed(self, market, retry):
        """Subsequent auctions ran in the ordinary book, including its vetoes and cash checks."""
        if not self._queued:
            return
        for order, log in zip(self.pending, self.log[-len(self.pending):], strict=True):
            s, day = order.symbol, market.day
            hit = self._queued.pop(s, None)
            if hit is None:
                continue
            if (
                order.quantity != -hit.shares or self._watch[s] != (hit.shares, hit.trigger)
                or log[:6] != (
                    order.signal, day, s, order.quantity, order.limit, order.reserve,
                )
            ):
                raise ValueError("conditional order quantity or identity changed")
            self._counts["attempts"] += 1
            self._counts["retry"] += order.second
            if s not in self.holdings:
                opening = market.auction(s)[0].opening
                self._counts["filled"] += 1
                self._counts["below"] += opening < hit.trigger
                self._note(day, s, hit, "filled", order.limit, opening, order.second)
                continue
            self._counts["rejected"] += 1
            if not order.second and retry.get(s) == hit.shares:
                self._again[s] = hit
                self._note(day, s, hit, "retry", order.limit, log[-1])
            else:
                self._miss(day, s, hit, log[-1])
        if self._queued:
            raise ValueError("lost conditional auction order")

    def _limit(self, market, s, hit, bar, auction, buys, sells):
        """Hypothetical full fill at the fixed limit after a strictly higher close."""
        limit = hit.trigger
        if not auction.lower < limit <= auction.upper:
            self._miss(hit.day, s, hit, "outside_or_at_floor")
            return
        q = orders.quote(self.setup.stress, s, hit.day, "sell", limit, hit.shares)
        reserve = max(ZERO, -q.cash_change)
        if reserve > self._free:
            self._miss(hit.day, s, hit, "sale_fee_unfunded")
            return
        self._free -= reserve
        order = orders.Order(self.days[-1], s, -hit.shares, limit, reserve, False)
        reason = "condition_limit" if bar.close > limit else self._below_reason
        self.log.append((order.signal, hit.day, s, order.quantity, limit, reserve, reason))
        self.audit["orders"] += 1
        self._counts["attempts"] += 1
        if bar.close <= limit:
            self.audit["reject_"+reason] += 1
            self._counts["rejected"] += 1
            self._miss(hit.day, s, hit, reason)
            return
        self._fill(market, order, q, reason, buys, sells)
        self._counts["filled"] += 1
        self._note(hit.day, s, hit, "filled", limit, q.total_cost)

    def _observe(self, market, s, n, trigger, buys, sells):
        if self.holdings.get(s) != n:
            raise ValueError("unreserved share count changed since the close")
        evidence, reason = _evidence(market, s)
        rejection = quantity_rejection("sell", n, held=n, sellable=n)
        if evidence is None or not trigger or rejection:
            self._counts["unknown"] += 1
            why = reason if evidence is None else rejection or "no_anchor"
            self._note(market.day, s, (market.day, trigger, n), why)
            return
        auction, bar = evidence
        status = daily_touch(
            auction.instrument, trigger=trigger, low=bar.low, active_before_open=True,
            suspended=False, invalidated=False,
        )
        self._counts["armed"] += 1
        self._counts[status] += 1
        if status == "not_reached":
            return
        hit = Hit(market.day, trigger, n)
        self._counts["gap"] += auction.opening < trigger
        self._note(market.day, s, hit, "possible", auction.opening, bar.low, bar.close,
                   auction.lower, auction.upper)
        self._touched[s] = hit
        if self.mode == "limit":
            self._limit(market, s, hit, bar, auction, buys, sells)

    def _after_open(self, market, blocked, retry, buys, sells, first):
        if not self.mode:
            return
        self._touched, self._again = {}, {}
        self._occupied = set(self._queued)
        self._delayed(market, retry)
        locked = {o.symbol for o in self.pending}
        previous, self._watch = self._watch, {}
        self._counts["positions"] += len(previous)
        for s, (n, trigger) in previous.items():
            if not self._monitors(s):
                # Count the prior close, including any shares sold by an ordinary order today.
                self._counts["unmonitored"] += 1
                if s in self.holdings:
                    self._watch[s] = self.holdings[s], None
                continue
            if s in blocked:
                bar = market.record(s)[0]
                d = market.day
                if (
                    bar is not None or s in market.inputs.events.get(d, {})
                    or (s, d) in market.batch.funds.events
                ):
                    self._counts["action"] += 1
                    trigger = None
                else:
                    self._counts["suspended"] += 1
            elif s in locked:
                self._counts["overlap"] += 1
            else:
                self._observe(market, s, n, trigger, buys, sells)
            if s in self.holdings:
                if trigger is None and market.record(s)[0] is not None:
                    # The first genuine post-action close arms only the following day.
                    trigger = threshold(s, market.mark(s))
                self._watch[s] = self.holdings[s], trigger

        # Today's first purchase starts a new continuous holding spell at its actual price.
        for _, _, s, n, _, price, *_ in self.fills[first:]:
            if n > 0 and s not in previous:
                self._counts["new"] += 1
                self._watch[s] = n, threshold(s, price) if self._monitors(s) else None
        if self._watch.keys() != self.holdings.keys():
            raise ValueError("missing price anchor or stale inventory")

    def _submit(self, market, equity, cash, hits, second):
        """Reserve only these sales. Do not generate a second portfolio rebalance."""
        if not hits:
            return (), cash
        sizes = {s: hit.shares for s, hit in hits.items()}
        if any(n != self.holdings.get(s) for s, n in sizes.items()):
            raise ValueError("unverified conditional sale balance")
        frozen = orders.freeze(
            market, {}, sizes, self.prices, equity, cash, self.setup.stress, self.audit,
            second=second, retry=sizes if second else None,
        )
        for order in frozen:
            s = order.symbol
            if order.quantity != -sizes[s] or order.second != second or s in self._queued:
                raise ValueError("modified conditional order or duplicate reservation")
            self._queued[s] = hits[s]
            cash -= order.reserve
            self._note(market.day, s, hits[s], "frozen", order.limit, order.reserve, second)
        for s in sorted(hits.keys()-self._queued.keys()):
            self._miss(market.day, s, hits[s], "not_reserved")
        return frozen, cash

    def _schedule(self, market, decision, equity, blocked, retry, cash):
        if not self.mode:
            return super()._schedule(market, decision, equity, blocked, retry, cash)
        # Triggered exits take priority over new or outstanding portfolio targets.
        self._occupied.update(self._touched)
        first = self._touched if self.mode == "next" else {}
        again, cash = self._submit(market, equity, cash, self._again, True)
        initial, cash = self._submit(market, equity, cash, first, False)
        if decision is not None:
            for s in self._occupied:
                if self.mode == "limit" and s in self.holdings:
                    # No fill and no live exit. An ordinary reduction may still be scheduled.
                    if s in decision and decision[s].shares > self.holdings[s]:
                        decision[s] = orders.Target(self.holdings[s], decision[s].weight)
                else:
                    decision.pop(s, None)
        occupied = self._occupied
        if self.mode == "limit" and decision is not None:
            occupied = occupied-self.holdings.keys()
        super()._schedule(market, decision, equity, blocked, retry, cash, occupied=occupied)
        self.pending = again + initial + self.pending
        self._free = self.cash - sum((o.reserve for o in self.pending), ZERO)
        if self._free < 0 or len(self.pending) != len({o.symbol for o in self.pending}):
            raise ValueError("overlapping or unfunded conditional instructions")

    def outcome(self, expected):
        result = super().outcome(expected)
        if self.mode and "blocked" not in result:
            c = self._counts
            if (
                c["possible"] != c["missed"]+c["filled"]+len(self._queued)
                or c["attempts"] != c["rejected"]+c["filled"]
                or c["armed"] != c["possible"]+c["not_reached"]
                or c["positions"] != sum(c[k] for k in (
                    "armed", "overlap", "action", "suspended", "unknown", "unmonitored",
                ))
                or c["missed"] != self._reasons.total()
            ):
                raise ValueError("conditional exits do not reconcile")
            record = dict(**c, pending=len(self._queued), reasons=dict(self._reasons))
            record["sha256"] = sources.ledger.replay.digest((
                VERSION, RATE, self.mode, record, self._journal.hexdigest(),
            ))
            result["condition"] = dict(**record, examples=self._examples[:])
        return result
