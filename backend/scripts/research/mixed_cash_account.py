"""Closed, research-only book for one start, one equity/ETF policy, and one fee schedule."""

from collections import Counter
from dataclasses import dataclass
from decimal import Decimal as D
from statistics import mean

from app.backtest.stock_scenario import UnsettledStockAction
from scripts.research import (
    industry_etf_signals as funds,
    mixed_account_metrics as metrics,
    mixed_cash_orders as orders,
    mixed_etf_actions as units,
    mixed_stock_actions as shares,
    replay_dynamic_stock_pool as replay,
)

VERSION = "mixed_account_v1"
INITIAL = D(50000)
ZERO = D()
FEES = ("commission", "stamp_duty", "transfer_fee", "handling_fee", "supervision_fee", "impact")


@dataclass(frozen=True, slots=True)
class Setup:
    name: str
    interval: int
    offset: int
    supplemental: bool
    stress: bool


class Book:
    tariffs = orders.TARIFFS

    def __init__(self, setup, market, *, trace=False):
        self.setup = setup
        self.tariffs = type(self).tariffs
        self._costs = orders.cost_model(setup.stress, self.tariffs)
        self.stocks = shares.Ledger(supplemental=setup.supplemental)
        self.funds = units.Ledger(market)
        self.cash = INITIAL
        self.holdings, self.prices = {}, {}
        self.pending, self.plan = (), None
        self.days, self.equity, self.invested = [], [], []
        self.fees = {k: ZERO for k in FEES}
        self.stock_cash = self.fund_cash = self.traded = ZERO
        self.stock_mv = self.fund_mv = self.fund_exposure = ZERO
        self.audit = Counter()
        self.fills, self.log = [], []
        self.detail = [] if trace else None
        self.failure = None

    def required(self):
        if self.failure is not None:
            return set()
        return (
            set(self.holdings) | {o.symbol for o in self.pending} | set(self.plan or {})
        ) - funds.INDUSTRIES.keys()

    def _fill(self, market, order, q, source, buys, sells):
        s, n, d = order.symbol, order.quantity, market.day
        held = self.holdings.get(s, 0)
        if held+n < 0 or q.amount <= 0:
            raise ValueError("unfunded sale or invalid fund notional")
        if held+n:
            self.holdings[s] = held+n
        else:
            self.holdings.pop(s)
            self.prices.pop(s)
        self.cash += q.cash_change
        self.traded += q.amount
        if s in funds.INDUSTRIES:
            self.fund_cash += q.cash_change
            self.audit["fund_trades"] += 1
        else:
            self.stock_cash += q.cash_change
            (buys if n > 0 else sells)[s] = abs(n)
            self.audit["stock_trades"] += 1
        if self.cash < 0 or len(self.holdings) > orders.SEATS:
            raise ValueError("cash or seat overflow at opening")
        for key in FEES:
            self.fees[key] += getattr(q, key)
        broker = self._costs.fund if s in funds.INDUSTRIES else self._costs.stock
        self.audit["minimum_charged"] += q.commission == broker.minimum
        self.fills.append((
            order.signal, d, s, n, order.limit, q.fill_price, q.total_cost, q.cash_change,
            self.cash, source, order.second,
        ))

    def _opening(self, market):
        d = market.day
        for s in self.holdings:
            if not market.listed(s):
                raise UnsettledStockAction(f"pending succession {s} on {d}")
        blocked = self.stocks.open(d, self.holdings, market.inputs, market.facts)
        blocked = blocked.union(self.funds.open(d, self.holdings))
        buys, sells, retry = {}, {}, {}
        first = len(self.fills)
        for order in self.pending:
            if not self.days or order.signal != self.days[-1]:
                raise ValueError("non-adjacent frozen instruction")
            s = order.symbol
            held = self.holdings.get(s, 0)
            q, reason = orders.execute(
                market, order, held, self.setup.stress, blocked, tariffs=self.tariffs,
            )
            self.log.append((
                order.signal, d, s, order.quantity, order.limit, order.reserve, reason,
            ))
            if q is None:
                self.audit["reject_"+reason] += 1
                if order.quantity < 0 and s not in blocked and not order.second:
                    retry[s] = -order.quantity
            else:
                self._fill(market, order, q, reason, buys, sells)

        # High and low are post-trade integrity checks, never auction inputs.
        for _, _, s, _, _, px, *_ in self.fills[first:]:
            bar = market.record(s)[0]
            if not (bar.low is not None and bar.high is not None and 0 < bar.low <= px <= bar.high):
                raise ValueError("opening outside the subsequent reported daily range")
        self._after_open(market, blocked, retry, buys, sells, first)
        self.pending = ()
        self.cash += self.stocks.close(d, self.holdings, buys, sells)
        self.cash += self.funds.close(d, self.holdings)
        if self.cash < 0:
            raise UnsettledStockAction(f"negative cash after settlement on {d}")
        return blocked, retry

    def _after_open(self, market, blocked, retry, buys, sells, first):
        """Optional post-auction activity, before either ledger settles the day."""

    def _mark(self, market):
        stock = fund = ZERO
        for s, n in self.holdings.items():
            price = self.prices[s] = market.mark(s, self.prices.get(s))
            if s in funds.INDUSTRIES:
                fund += n*price
            else:
                stock += n*price
        self.stock_mv, self.fund_mv = stock, fund
        value = stock+fund
        due = self.stocks.receivable+self.funds.receivable
        equity = value+self.cash+due
        if equity <= 0 or due < 0:
            raise ValueError("invalid close")
        self.fund_exposure += fund/equity
        self.days.append(market.day)
        self.equity.append(equity)
        self.invested.append(value)
        self.audit["mixed_days"] += bool(stock and fund)
        self.audit["stock_days"] += bool(stock)
        self.audit["fund_days"] += bool(fund)
        self.audit["holding_days"] += len(self.holdings)
        if self.detail is not None:
            self.detail.append((market.day, equity, self.cash, stock, fund, due))
        return equity

    def decision(self, market, candidates, equity):
        """Return None to wait, or a share plan (including {} to exit) for this close."""
        cfg = self.setup
        elapsed = len(self.days)-1-cfg.offset
        if elapsed < 0 or elapsed % cfg.interval:
            return None
        return orders.targets(
            market, cfg.name, candidates[cfg.name], self.holdings, equity, cfg.stress, self.audit,
            tariffs=self.tariffs,
        )

    def _schedule(
        self, market, decision, equity, blocked, retry, cash, *, occupied=frozenset(),
    ):
        if decision is None and self.plan is None:
            return
        second = decision is None
        if not second:
            if self.plan is not None:
                raise ValueError("a fresh plan cannot replace an unprocessed second batch")
            self.plan = decision
        # Only failed first sales can retry. An action invalidates the old target.
        self.pending = orders.freeze(
            market, self.plan, self.holdings, self.prices, equity, cash, self.setup.stress,
            self.audit, second=second, invalidated=blocked | occupied if second else occupied,
            retry=retry if second else None, tariffs=self.tariffs,
        )
        if second:
            self.plan = None

    def step(self, market, candidates):
        if self.failure is not None:
            return
        try:
            blocked, retry = self._opening(market)
            equity = self._mark(market)
            decision = self.decision(market, candidates, equity)
            self._schedule(market, decision, equity, blocked, retry, self.cash)
        except (UnsettledStockAction, replay.UnresolvedStockMark) as exc:
            self.failure = str(exc)

    def outcome(self, expected):
        c = self.setup
        row = dict(
            name=c.name, interval=c.interval, offset=c.offset,
            supplemental=c.supplemental, stress=c.stress, first_signal=expected[c.offset],
        )
        if self.failure:
            return dict(**row, blocked=self.failure, completed_closes=len(self.days))
        try:
            stock = self.stocks.summary()
        except UnsettledStockAction as exc:
            return dict(**row, blocked=str(exc), completed_closes=len(self.days))
        fund = self.funds.summary()
        stock_pnl = self.stock_cash+stock["net_cash"]+stock["receivable"]+self.stock_mv
        fund_pnl = self.fund_cash+D(fund["cash_paid"])+D(fund["receivable"])+self.fund_mv
        friction = sum(self.fees.values(), ZERO)
        if (
            self.days != expected or self.equity[-1]-INITIAL != stock_pnl+fund_pnl
            or self.audit["decisions"] != len(expected[c.offset::c.interval])
            or self.audit["orders"] != len(self.log)+len(self.pending)
            or len(self.fills) != self.audit["stock_trades"]+self.audit["fund_trades"]
            or sum((line[6] for line in self.fills), ZERO) != friction
            or sum((line[7] for line in self.fills), ZERO) != self.stock_cash+self.fund_cash
            or len(self.prices) != len(self.holdings)
        ):
            raise ValueError("unreconciled account or calendar")
        summary = metrics.summarize(expected, self.equity, self.invested)
        exposure = self.fund_exposure/len(expected)
        result = dict(
            **row, **summary, trades=len(self.fills), turnover=self.traded/mean(self.equity),
            fees=self.fees, friction=friction, stock_pnl=stock_pnl, fund_pnl=fund_pnl,
            fund_exposure=exposure, stock_exposure=summary["exposure"]-exposure,
            audit=self.audit, pending=len(self.pending), equity_sha256=replay.digest(self.equity),
            fills_sha256=replay.digest(self.fills), orders_sha256=replay.digest(self.log),
            cash=self.cash, stock_gross=stock["cash_paid"], tax=stock["tax_debited"],
            pending_tax=stock["tax"]["pending_tax"], grants=stock["grant_events"],
            declined=stock["declined_rights"], deferred=stock["deferred"],
            fund_paid=D(fund["cash_paid"]), splits=fund["splits"], merges=fund["merges"],
            stock_actions=replay.digest(stock), fund_actions=replay.digest(fund),
        )
        if self.detail is not None:
            filled = {(t[1], t[2]) for t in self.fills}
            result["trace"] = dict(
                daily=self.detail, fills=self.fills, rejected=[
                    r for r in self.log if (r[1], r[2]) not in filled
                ],
                stock=stock, fund=fund,
                holdings={s: (n, self.prices[s]) for s, n in sorted(self.holdings.items())},
            )
        return result
