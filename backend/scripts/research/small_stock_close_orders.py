"""Fixed-share cash-account experiment. Does not create, submit or route broker orders."""

from collections import Counter, defaultdict
from copy import copy, deepcopy
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal as D
from statistics import mean

from app.backtest.engine import BacktestResult, BacktestTrade, EquitySnapshot, PositionSnapshot
from app.backtest.stock_scenario import (
    StockExecutionStress,
    StockReplayScenario,
    UnsettledStockAction,
)
from app.portfolio import PortfolioAsset, PortfolioBuilder, PortfolioConstraints
from scripts.research import replay_dynamic_stock_pool as replay, small_stock_account as small

LOSS_SCALE = D("0.10")


@dataclass(frozen=True)
class Instruction:
    decision: date
    symbol: str
    previous: int
    target: int
    quantity: int
    limit: D
    reserved: D


@dataclass
class Book:
    costs: small.Costs
    policy: object
    floor: D = D()
    cash: D = small.CASH
    peak: D = small.CASH
    positions: dict = field(default_factory=lambda: defaultdict(int))
    prices: dict = field(default_factory=dict)
    trades: list = field(default_factory=list)
    daily: list = field(default_factory=list)
    holdings: list = field(default_factory=list)
    orders: list = field(default_factory=list)
    pending: dict = field(default_factory=dict)
    retry_sells: dict = field(default_factory=dict)
    deferred_buys: dict = field(default_factory=dict)
    counts: Counter = field(default_factory=Counter)
    budgets: list = field(default_factory=list)
    settings: dict = field(default_factory=lambda: dict(small.SETTINGS))

    def quote(self, symbol, d, price, quantity, side):
        return self.costs.apply(
            reference_price=price, quantity=quantity, side=side,
            symbol=symbol, security_type="stock", trade_date=d,
        )

    def opening(self, d, inputs, scenario):
        # Only pre-existing cash backs the whole batch. No morning sale proceeds or dividends.
        before = self.cash
        events = inputs.events.get(d, {})
        due = scenario.apply_at_open(
            d, self.positions, {
                s for s in events if (s, d) in inputs.quotes
                and (s, d) not in inputs.suspended_days and (s, d) not in inputs.marks
                and not inputs.quotes[s, d].is_suspended
            },
        )
        reserved = sum((o.reserved for o in self.pending.values()), D())
        if reserved > before:
            raise ValueError("overreserved opening batch")
        for s, order in sorted(self.pending.items(), key=lambda p: (p[1].quantity > 0, p[0])):
            if order.decision >= d or s != order.symbol or not order.quantity:
                raise ValueError("invalid opening instruction")
            buy = order.quantity > 0
            q = abs(order.quantity)
            side = "buy" if buy else "sell"
            reason = self.check_open(inputs, scenario, d, order)
            if reason:
                self.counts[f"{side}:{reason}"] += 1
                if not buy:
                    # A past partial share target no longer means the same thing after a grant.
                    if not order.target or order.previous == self.positions[s]:
                        self.retry_sells[s] = order.target
                    else:
                        self.counts["cancel_after_share_change"] += 1
                continue
            bar = inputs.quotes[s, d]
            quote = self.quote(s, d, bar.open, q, side)
            amount = q*quote.fill_price
            if buy:
                needed = amount + quote.total_fee
                if needed > order.reserved or needed > before:
                    raise ValueError("fill exceeded precommitted buy cash")
                before -= needed
                self.cash -= needed
            else:
                if q > self.positions[s]:
                    raise ValueError("uncovered sell")
                self.cash += amount - quote.total_fee
            self.positions[s] += order.quantity
            self.trades.append(BacktestTrade(
                order.decision, d, s, side, q, bar.open,
                quote.fill_price, quote.total_fee, self.cash,
            ))
        self.pending.clear()
        self.cash += due

    def check_open(self, inputs, scenario, d, order):
        s = order.symbol
        key = s, d
        if s in inputs.events.get(d, {}):
            return "corporate_action"
        if (
            key in inputs.suspended_days or key in inputs.marks or key not in inputs.quotes
            or inputs.quotes[key].is_suspended
        ):
            return "no_real_open"
        if self.positions[s] != order.previous:
            raise ValueError("stock position changed after freeze")
        bar = inputs.quotes[key]
        check = self.policy.check(bar)
        buy = order.quantity > 0
        q = abs(order.quantity)
        side = "buy" if buy else "sell"
        if not (check.can_buy if buy else check.can_sell):
            return check.reason or "blocked"
        _, upper, lower = self.policy.bands[key]
        if lower is None or upper is None or not lower <= order.limit <= upper:
            return "order_limit_outside_band"
        if scenario.stress.reject_quantity(s, side, q, self.positions[s]):
            return "star_minimum"
        fill = self.quote(s, d, bar.open, q, side).fill_price
        if (buy and fill > order.limit) or (not buy and fill < order.limit):
            return "outside_limit"
        return None

    def mark(self, d, inputs):
        value = D()
        for s, q in sorted(self.positions.items()):
            if not q:
                continue
            key = s, d
            bar = inputs.quotes.get(key) or inputs.marks.get(key)
            if key not in inputs.suspended_days:
                if not bar or not bar.close or bar.close <= 0:
                    raise replay.UnresolvedStockMark(f"missing held price {key}")
                self.prices[s] = bar.close
            if s not in self.prices:
                raise replay.UnresolvedStockMark(f"missing carry price {key}")
            position = PositionSnapshot(d, s, q, self.prices[s], self.prices[s]*q)
            self.holdings.append(position)
            value += position.market_value
        equity = self.cash + value
        if self.cash < 0 or equity <= 0:
            raise ValueError("invalid cash or equity")
        self.peak = max(self.peak, equity)
        self.daily.append(EquitySnapshot(d, self.cash, value, equity))

    def freeze(self, d, inputs, requests, *, second=False):
        # Only today's observed closes and holdings enter this decision.
        equity = self.daily[-1].total_equity
        if self.daily[-1].trade_date != d or self.pending:
            raise ValueError("cannot reuse an old close or an open batch")
        industries = inputs.industries[d]
        held = {s for s, q in self.positions.items() if q}
        prices = {}
        for s in sorted(held | requests.keys()):
            key = s, d
            bar = inputs.quotes.get(key)
            if bar and key not in inputs.suspended_days and not bar.is_suspended:
                prices[s] = bar.close
            elif s in held:
                prices[s] = self.prices[s]
        room = self.cash - equity*self.settings["cash_reserve_rate"]
        industry_value = defaultdict(D)
        for s in sorted(held):
            industry_value[industries.get(s, "unknown")] += self.positions[s]*prices[s]
        for s in sorted(requests):
            target = requests[s]
            held_qty = self.positions.get(s, 0)
            if target == held_qty:
                continue
            key = s, d
            bar = inputs.quotes.get(key)
            if (
                not bar or bar.is_suspended or key in inputs.suspended_days or key in inputs.marks
                or bar.close <= 0
            ):
                self.counts["no_signal_price"] += 1
                if target < held_qty:
                    self.retry_sells[s] = target
                continue
            price = prices[s]
            if target < held_qty:
                limit = (price*D("0.90")).quantize(small.CENT, ROUND_CEILING)
                order = Instruction(d, s, held_qty, target, target-held_qty, limit, D())
            else:
                if self.policy.status.get(key) != "normal":
                    self.counts["non_normal_buy"] += 1
                    continue
                extra = (target-held_qty)//small.LOT*small.LOT
                limit = (price*D("1.10")).quantize(small.CENT, ROUND_FLOOR)
                industry = industries.get(s, "unknown")
                single = equity*self.settings["max_symbol_weight"]-price*held_qty
                group = equity*self.settings["max_industry_weight"]-industry_value[industry]
                if extra <= 0:
                    self.counts["sub_lot_change"] += 1
                    continue
                # Reserve the whole planned order at its limit. Rates do not rise overnight.
                cost = self.quote(s, d, limit, extra, "buy")
                reserve = extra*limit + cost.total_fee
                if extra*price < self.floor:
                    self.counts["below_ticket"] += 1
                    continue
                if reserve > single or reserve > group:
                    self.counts["single_cap" if reserve > single else "industry_cap"] += 1
                    continue
                if reserve > room:
                    self.counts["defer" if not second else "no_capacity"] += 1
                    if not second:
                        self.deferred_buys[s] = target
                    continue
                room -= reserve
                industry_value[industry] += reserve
                order = Instruction(d, s, held_qty, target, extra, limit, reserve)
            self.pending[s] = order
            self.orders.append(order)

    def allocate(self, d, inputs, weights, guard):
        if sum(weights.values()) > 1 or any(not w.is_finite() or w < 0 for w in weights.values()):
            raise ValueError("invalid weight schedule")
        self.counts["superseded"] += len(self.retry_sells) + len(self.deferred_buys)
        self.retry_sells.clear()
        self.deferred_buys.clear()
        equity = self.daily[-1].total_equity
        loss = 1 - equity/self.peak
        multiplier = 1/(1+loss/LOSS_SCALE) if guard else D(1)
        names = {s for s, q in self.positions.items() if q} | weights.keys()
        assets = []
        for s in sorted(names):
            key = s, d
            bar = inputs.quotes.get(key)
            weight = weights.get(s, D()) * multiplier
            if not bar or key in inputs.suspended_days or key in inputs.marks or bar.is_suspended:
                if weight:
                    raise ValueError("positive target without a real close")
                if not self.positions.get(s):
                    continue
                price = self.prices[s]
            else:
                price = bar.close
            assets.append(PortfolioAsset(
                symbol=s, price=price, requested_weight=weight, lot_size=small.LOT,
                current_quantity=self.positions.get(s, 0), security_type="stock",
                industry=inputs.industries[d].get(s, "unknown"),
            ))
        self.budgets.append((d, sum(weights.values(), D()), multiplier, loss))
        if not assets:
            return
        plan = PortfolioBuilder().build(
            assets=assets, cash=self.cash, constraints=PortfolioConstraints(**self.settings),
        )
        self.counts["rounded_zero"] += sum(
            t.requested_weight > 0 and not t.target_quantity for t in plan.targets
        )
        self.freeze(d, inputs, {t.symbol: t.target_quantity for t in plan.targets})

    def follow_up_buys(self, d, inputs):
        """Optional new buy intents for a non-rebalance close. Never alter the opening batch."""
        return None

    def next_close(self, d, inputs, *, extra=None):
        requests = dict(extra or {})
        if requests.keys() & (self.deferred_buys.keys() | self.retry_sells.keys()):
            raise ValueError("duplicate secondary order")
        for s, target in self.deferred_buys.items():
            if s in inputs.events.get(d, {}) or self.positions.get(s, 0) >= target:
                self.counts["cancel_deferred"] += 1
            else:
                requests[s] = target
        for s, target in self.retry_sells.items():
            if s in requests:
                raise ValueError("opposite instructions")
            if s in inputs.events.get(d, {}) and target:
                self.counts["cancel_retry"] += 1
            elif self.positions.get(s, 0) > target:
                requests[s] = target
        self.deferred_buys.clear()
        self.retry_sells.clear()
        if requests:
            self.freeze(d, inputs, requests, second=True)

    def projected_exposure(self, d, inputs):
        """Only frozen orders valued at today's close. No forecast of tomorrow's fills."""
        point = self.daily[-1]
        if point.trade_date != d or any(o.decision != d for o in self.pending.values()):
            raise ValueError("inconsistent projection date")
        value = point.market_value + sum(
            (o.quantity*inputs.quotes[o.symbol, d].close for o in self.pending.values()), D(),
        )
        if not 0 <= value <= point.total_equity:
            raise ValueError("invalid closing order projection")
        return value/point.total_equity

    def advance(self, sessions, inputs, settlement, weights, guard, on_plan=None):
        for d in sessions:
            self.opening(d, inputs, settlement)
            self.mark(d, inputs)
            if d in weights:
                self.allocate(d, inputs, weights[d], guard)
                if on_plan is not None:
                    on_plan(d, self.projected_exposure(d, inputs))
            else:
                extra = self.follow_up_buys(d, inputs)
                if self.deferred_buys or self.retry_sells or extra:
                    self.next_close(d, inputs, extra=extra)

    def validate_orders(self, sessions):
        if [p.trade_date for p in self.daily] != sessions or not self.budgets:
            raise ValueError("incomplete closing account")
        index = {d: i for i, d in enumerate(sessions)}
        orders = {(o.decision, o.symbol): o for o in self.orders}
        if len(orders) != len(self.orders):
            raise ValueError("duplicate closing order")
        for trade in self.trades:
            order = orders[trade.signal_date, trade.symbol]
            if (
                index[trade.trade_date] != 1 + index[trade.signal_date]
                or trade.quantity != abs(order.quantity)
                or (order.quantity > 0) != (trade.side == "buy")
            ):
                raise ValueError("quantity or execution day changed")
            if (
                trade.side == "sell" and trade.quantity % small.LOT
                and (order.previous - trade.quantity) % small.LOT
                and small.stock_board(trade.symbol) != small.StockBoard.STAR
            ):
                raise UnsettledStockAction("unverified partial odd-lot sale")
        return index

    def finish(self, con, inputs, sessions):
        if not self.daily:
            raise ValueError("incomplete closing account")
        equity = [p.total_equity for p in self.daily]
        result = BacktestResult(
            small.CASH, equity[-1], equity[-1]/small.CASH-1, self.trades, self.holdings, self.daily,
        )
        replay.verify_execution(con, result, inputs.marks, inputs.events, inputs.suspended_days)
        origins = self.policy.report(inputs.quotes, None, result)["fill_band_origins"]
        index = self.validate_orders(sessions)
        costs = small.cost_summary(self.trades, self.costs)
        counts = Counter(p.trade_date for p in self.holdings)
        zero = sum(not value for _, value, _, _ in self.budgets)
        row = dict(
            **small.drawdown_path(self.daily, small.CASH),
            total=result.total_return, pnl=equity[-1]-small.CASH, final=equity[-1],
            decisions=len(self.budgets), zero_budget=zero, all_cash=zero == len(self.budgets),
            mean_budget=mean([w*scale for _, w, scale, _ in self.budgets]),
            exposure=mean([p.market_value/p.total_equity for p in self.daily]),
            average_names=D(len(self.holdings))/len(sessions),
            peak_names=max(counts.values(), default=0), invested_days=len(counts),
            flat_days=len(sessions)-len(counts), terminal_value=self.daily[-1].market_value,
            pending=len(self.pending)+len(self.retry_sells)+len(self.deferred_buys),
            max_weight=max((
                p.market_value/equity[index[p.trade_date]] for p in self.holdings
            ), default=D()),
            orders=len(self.orders), trades=len(self.trades), origins=origins, reasons=self.counts,
            costs=costs, turnover=costs["notional"]/mean(equity),
            orders_sha256=replay.digest(self.orders), decisions_sha256=replay.digest(self.budgets),
            trades_sha256=replay.digest(self.trades), equity_sha256=replay.digest(equity),
        )
        if not self.trades and zero != len(self.budgets):
            row.update(blocked="no fills")
            for key in ("total", "pnl", "final", "drawdown"):
                del row[key]
            return row, None
        return row, result


def run(
    con, sessions, market, weights, scenario, *,
    guard=False, floor=D(), on_plan=None, book_type=Book,
):
    inputs, inferred = market
    costs = small.Costs(scenario)
    policy = copy(inputs.audit if scenario == "stored" else inferred)
    policy.evidence = deepcopy(policy.evidence)
    policy.slippage = costs.bps/10000
    if (
        not isinstance(policy, small.StatusAudit) or policy.provisional_keys
        or not weights.keys() <= set(sessions) or sessions != sorted(set(sessions))
    ):
        raise ValueError("invalid closing order inputs")
    settlement = StockReplayScenario(
        inputs.events, inputs.industries, costs.dividend_tax, use_plan_quantities=True,
        stress=StockExecutionStress(star_minimum=True),
    )
    book = book_type(costs, policy, floor)
    try:
        book.advance(sessions, inputs, settlement, weights, guard, on_plan)
        return book.finish(con, inputs, sessions)
    except (UnsettledStockAction, replay.UnresolvedStockMark) as exc:
        return dict(blocked=str(exc), trades_before_block=len(book.trades)), None
