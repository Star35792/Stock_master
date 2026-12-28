"""Fixed-share main-board research accounts. Never routes orders to a broker."""

from collections import Counter
from decimal import Decimal as D
from fractions import Fraction
from statistics import mean

from scripts.research import (
    compare_small_stock_etf as costs,
    replay_dynamic_stock_pool as replay,
    replay_small_stock_continuous as carry,
    small_stock_account as small,
    small_stock_close_orders as locked,
)

SETTINGS = {**small.SETTINGS, "cash_reserve_rate": D()}
MODES = ("base", "stress", "decline_floor")


def verify_spread(weights, trend):
    """A recurring decimal can lose an entire lot at an exact price boundary."""
    total = sum(map(Fraction, trend.values()), Fraction())
    if bool(weights) != bool(trend) or any(
        Fraction(w)*len(weights) != total for w in weights.values()
    ):
        raise ValueError("spread cannot be represented uniformly before lot rounding")


class Book(locked.Book):
    """Re-check the same dated permission on ordinary, deferred and actual buy events."""

    def __init__(self, universe, charges):
        super().__init__(charges, None, settings=SETTINGS.copy())
        self.universe = universe
        self.audit = Counter()

    def require_identity(self, symbol, day):
        if not self.universe.admits(symbol, day):
            raise ValueError(f"invalid main-board identity {symbol} {day}")

    def eligible(self, symbol, day):
        return self.universe.can_add(symbol, day, self.policy.status.get((symbol, day)))

    def allocate(self, d, inputs, weights, guard):
        if guard or any(w <= 0 or not self.eligible(s, d) for s, w in weights.items()):
            raise ValueError("unauthorized positive target or unplanned risk overlay")
        self.audit["targets"] += len(weights)
        super().allocate(d, inputs, weights, guard)

    def freeze(self, d, inputs, requests, *, second=False):
        accepted = {}
        for s, target in requests.items():
            self.require_identity(s, d)
            if target > self.positions.get(s, 0) and not self.eligible(s, d):
                self.audit["refused_deferred" if second else "refused_buy"] += 1
                continue
            accepted[s] = target
        count = len(self.orders)
        super().freeze(d, inputs, accepted, second=second)
        for order in self.orders[count:]:
            if order.quantity > 0 and (
                not self.eligible(order.symbol, d) or order.quantity % small.LOT
            ):
                raise ValueError("unauthorized or odd-lot buy order")
            self.audit["buy_orders" if order.quantity > 0 else "sell_orders"] += 1

    def check_open(self, inputs, scenario, d, order):
        # A status seen on the execution day may veto a fill, never resize a previous order.
        if order.quantity > 0 and not self.eligible(order.symbol, d):
            self.audit["refused_open"] += 1
            return "opening_permission"
        return super().check_open(inputs, scenario, d, order)

    def opening(self, d, inputs, scenario):
        # Stop this account before any part of the batch can fill after a delisting.
        for symbol, q in self.positions.items():
            if q and not self.universe.admits(symbol, d):
                raise replay.UnresolvedStockMark(f"held outside main-board lifetime {(symbol, d)}")
        count = len(self.trades)
        super().opening(d, inputs, scenario)
        for trade in self.trades[count:]:
            s = trade.symbol
            # Daily extremes are only ex-post diagnostics, unavailable to either order decision.
            bar = inputs.quotes[s, d]
            if (
                bar.low is None or bar.high is None or not 0 < bar.low <= bar.open <= bar.high
                or trade.fill_price != bar.open or trade.reference_price != bar.open
                or trade.fill_price % small.CENT
            ):
                raise ValueError("inconsistent observed opening execution")
            self.require_identity(s, d)
            state = self.policy.status.get((s, d))
            if trade.side == "buy" and not self.eligible(s, d):
                raise ValueError("unauthorized opening purchase")
            self.audit[f"{trade.side}_{state}"] += 1
            self.audit[f"{trade.side}_{s[-2:]}"] += 1
            self.audit["adjacent_fills"] += (s, d) in self.policy.adjacent_keys

    def mark(self, d, inputs):
        for s, q in self.positions.items():
            if not q:
                continue
            if not self.universe.admits(s, d):
                raise replay.UnresolvedStockMark(f"held outside main-board lifetime {(s, d)}")
            state = (
                "suspended" if (s, d) in inputs.suspended_days
                else self.policy.status.get((s, d), "unknown")
            )
            self.audit[f"held_{state}"] += 1
        super().mark(d, inputs)


class Account(carry.Account):
    def __init__(self, mode, universe):
        if mode not in MODES:
            raise ValueError("unknown main-board settlement model")
        super().__init__(mode)
        self.book = Book(universe, costs.OpeningCosts(self.book.costs.scenario))

    def summary(self, days, grid, ends):
        b = self.book
        a = b.audit
        if (
            a["buy_orders"] + a["sell_orders"] != len(b.orders)
            or a["buy_normal"] != a["buy_SH"] + a["buy_SZ"]
            or a["buy_normal"] + a["sell_SH"] + a["sell_SZ"] != len(b.trades)
        ):
            raise ValueError("incomplete permission audit")
        proof = dict(
            audit=a, days=len(b.daily), adjustments=self.actions, pending=len(b.pending),
            deferred=len(b.deferred_buys), retries=len(b.retry_sells),
            orders=len(b.orders), trades=len(b.trades), reasons=b.counts,
            orders_sha256=replay.digest(b.orders), trades_sha256=replay.digest(b.trades),
        )
        if self.failure:
            return {**proof, **self.failure}
        if [d for d, *_ in b.budgets] != grid or not self.boundaries:
            raise ValueError("missing main-board decision")
        try:
            b.validate_orders(days)
        except locked.UnsettledStockAction as exc:
            return dict(**proof, blocked=str(exc))
        if not b.trades and any(w for _, w, _, _ in b.budgets):
            return dict(**proof, blocked="no fills")
        levels = [p.total_equity for p in b.daily]
        fees = costs.expenses(b.trades, b.costs)
        if (
            sum(self.origins.values()) != len(b.trades)
            or self.origins.get("adjacent_close", 0) != a["adjacent_fills"]
            or fees["buy"] != a["buy_normal"] or fees["sell"] != a["sell_SH"] + a["sell_SZ"]
        ):
            raise ValueError("missing dated fill evidence")
        return dict(
            **proof, **small.drawdown_path(b.daily, small.CASH), costs=fees,
            total=levels[-1]/small.CASH-1, final=levels[-1],
            exposure=mean(p.market_value/p.total_equity for p in b.daily),
            flat_days=sum(not p.market_value for p in b.daily),
            terminal_value=b.daily[-1].market_value, peak_names=self.peak_names,
            turnover=fees["notional"]/mean(levels), decisions=len(b.budgets),
            mean_budget=mean(w for _, w, _, _ in b.budgets),
            zero_budget=sum(not w for _, w, _, _ in b.budgets),
            equity_sha256=replay.digest(levels), month_ends=[levels[i] for i in ends],
        )
