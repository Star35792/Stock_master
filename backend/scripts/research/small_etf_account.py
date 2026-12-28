"""Daily 100-unit ETF orders and a second, independent cash/position reconciliation."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal as D

from app.backtest import DailyEventBacktestEngine, TargetWeightSignal
from app.backtest.engine import (
    BacktestExecutionEvent,
    EquitySnapshot,
    PendingOpeningOrder,
    ResearchOpeningOrderPolicy,
)
from app.backtest.fees import FeeResult
from scripts.research import small_etf_market as m

CENT = D(".01")
TICK = m.equity.ETF_TICK
RATE, MINIMUM = D(".00015"), D(5)
MODES = {"base": (15, 0), "stress": (50, 0), "delay": (50, 3)}
OUTSIDE = "frozen ETF limit outside execution band"


def money(x):
    return x.quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class Charge(FeeResult):
    impact: D

    @property
    def total_fee(self):
        # The opening quote stays on tick. Cash is charged once, including on sells.
        return super().total_fee + self.impact


@dataclass(frozen=True)
class Costs:
    bps: int
    version = "small_etf_open_costs_v1"
    name = "small_etf_open_costs"

    def apply(self, *, reference_price, quantity, side, symbol, security_type, trade_date):
        if (
            side not in ("buy", "sell") or security_type != "etf" or symbol not in m.SYMBOLS
            or not isinstance(reference_price, D) or not reference_price.is_finite()
            or reference_price <= 0 or reference_price % TICK
            or type(quantity) is not int or quantity <= 0 or quantity % m.LOT
            or type(self.bps) is not int or self.bps not in (15, 50)
        ):
            raise ValueError("invalid ETF fee or execution input")
        amount = reference_price*quantity
        return Charge(
            fill_price=reference_price, commission=max(MINIMUM, money(amount*RATE)),
            stamp_duty=D(), transfer_fee=D(), exchange_fee=D(), slippage_cost=D(),
            impact=money(amount*self.bps/10000),
        )


class FundEngine(DailyEventBacktestEngine):
    def _quote_frozen_opening_order(self, order, bar, cash, policy):
        quote, reason = super()._quote_frozen_opening_order(order, bar, cash, policy)
        if quote is not None and order.quantity_delta > 0 and (
            order.buy_price_ceiling is None
            or not bar.limit_down <= order.buy_price_ceiling <= bar.limit_up
        ):
            # Ex-date bands can invalidate a price that looked reasonable last close.
            return None, OUTSIDE
        return quote, reason


@dataclass
class Tape:
    calendar: list
    days: list
    bars: dict
    events: list
    signals: list
    mode: str


def tape(data, weights, *, start, offset, rule, mode, end=None):
    first = data.days.index(start)
    last = data.days.index(end or data.days[-1])
    if (
        first < m.LOOKBACK or last <= first or mode not in MODES or rule not in m.RULES
        or type(offset) is not int or not 0 <= offset < m.INTERVAL
    ):
        raise ValueError("unregistered period, strategy or execution")
    days = data.days[first:last+1]
    signals = []
    for d in days[offset::m.INTERVAL]:
        aims = weights[d] if rule == "inverse" else m.FIXED[rule]
        if min(aims) < 0 or sum(aims)-m.BUDGET > D("1e-20"):
            raise ValueError("invalid budget")
        signals.extend(TargetWeightSignal(d, s, w) for s, w in zip(m.SYMBOLS, aims, strict=True))
    return Tape(
        data.days[first:last+2], days, {s: data.bars[s][first:last+1] for s in m.SYMBOLS},
        [x for x in data.actions if start <= x.record_date and x.ex_date <= days[-1]],
        signals, mode,
    )


def execute(t, *, engine_type=FundEngine):
    bps, delay = MODES[t.mode]
    return engine_type(initial_cash=m.CASH, lot_size=m.LOT, fee_model=Costs(bps)).run(
        bars=[b for series in t.bars.values() for b in series], signals=t.signals,
        execution_calendar=dict.fromkeys(m.SYMBOLS, t.calendar),
        research_cash_dividends=t.events, research_observed_through=t.days[-1],
        research_opening_orders=ResearchOpeningOrderPolicy(
            require_price_limits=True, price_tick=TICK, sell_open_delay=delay,
        ),
    )


@dataclass
class Leg:
    quantity: int = 0
    flow: D = D()
    receivable: D = D()
    stats: Counter = field(default_factory=Counter)

    def fill(self, trade, order, bar, bps, gap):
        s = self.stats
        buy = trade.side == "buy"
        q = trade.quantity
        value = q*bar.open
        fee = max(MINIMUM, money(value*RATE))
        impact = money(value*bps/D(10000))
        if (
            trade.side not in ("buy", "sell") or trade.symbol != bar.symbol
            or trade.trade_date != bar.trade_date or trade.signal_date >= trade.trade_date
            or trade.fill_price != bar.open or trade.reference_price != bar.open
            or trade.commission != fee+impact or q <= 0 or q % m.LOT
            or order.quantity_delta != (q if buy else -q)
            or bar.is_suspended or bar.open % TICK or not bar.limit_down <= bar.open <= bar.limit_up
            or buy and (
                gap != 0 or bar.open == bar.limit_up
                or not bar.open <= order.buy_price_ceiling <= bar.limit_up
                or value+fee+impact > order.reserved_cash
            )
            or not buy and (gap < 0 or q > self.quantity or bar.open == bar.limit_down)
        ):
            raise ValueError("fill differs from locked quantity, price, fees or band")
        self.quantity += order.quantity_delta
        change = (-value if buy else value)-fee-impact
        self.flow += change
        s[trade.side] += 1
        s["notional"] += value
        s["commission"] += fee
        s["minimum"] += int(fee == MINIMUM)
        s["impact"] += impact
        s["max_day_amount_share"] = max(s["max_day_amount_share"], value/bar.amount)
        return change

    def lock(self, order, weight, equity, close, available, bps):
        requested = int(equity*weight/(close*m.LOT))*m.LOT
        wanted = requested-self.quantity
        qty = order.quantity_delta
        ceiling = (close*D("1.10")).quantize(TICK, rounding=ROUND_DOWN)

        def reserve(n):
            if n <= 0:
                return D()
            amount = n*ceiling
            return amount + max(MINIMUM, money(amount*RATE)) + money(amount*bps/10000)

        if (
            qty % m.LOT or (wanted <= 0 and qty != wanted)
            or wanted > 0 and (qty < 0 or qty > wanted or order.buy_price_ceiling != ceiling)
            or wanted > qty and reserve(qty+m.LOT) <= available
            or wanted <= 0 and order.buy_price_ceiling is not None
            or order.reserved_cash != reserve(qty) or order.reserved_cash > available
        ):
            raise ValueError("unexpected ETF order or cash reservation")
        self.stats["zero_target"] += int(weight == 0)
        self.stats["sub_lot_target"] += int(weight > 0 and requested == 0)
        self.stats["cash_clipped"] += int(wanted > qty)
        self.stats["orders"] += int(qty != 0)
        return order.reserved_cash


def group(items, key):
    result = defaultdict(list)
    for x in items:
        result[getattr(x, key)].append(x)
    return result


def rejection(bar, order, elapsed, delay):
    buy = order.quantity_delta > 0
    if not buy and elapsed < delay:
        return "frozen sell opening unavailable in stress"
    if bar.is_suspended:
        return "security is suspended"
    if not bar.limit_down <= bar.open <= bar.limit_up:
        raise ValueError("unexpected opening band")
    if buy and bar.open > order.buy_price_ceiling:
        return "modeled fill exceeds frozen buy ceiling"
    if buy and not bar.limit_down <= order.buy_price_ceiling <= bar.limit_up:
        return OUTSIDE
    if buy and bar.open == bar.limit_up:
        return "open is at or above limit-up; buy unavailable"
    if not buy and bar.open == bar.limit_down:
        return "open is at or below limit-down; sell unavailable"
    return None


def verify_timeline(t, result, orders, signals, delay):
    """Require the first eligible opening, or an explicit rejection on every missed open."""
    pending, expected, events = {}, [], []
    if set(t.days) != result.closing_opening_orders.keys():
        raise ValueError("incomplete pending order ledger")
    for i, d in enumerate(t.days):
        next_day = t.calendar[i+1] if i+1 < len(t.calendar) else None
        if pending:
            priority = sorted(pending, key=lambda s: (pending[s][0].quantity_delta > 0, s))
            for s in priority:
                order, weight, start = pending.pop(s)
                reason = rejection(t.bars[s][i], order, i-start, delay)
                if not reason:
                    expected.append((order.signal_date, d, s, order.quantity_delta))
                    continue
                side = "buy" if order.quantity_delta > 0 else "sell"
                retry = next_day if side == "sell" else None
                if retry:
                    pending[s] = order, weight, start
                events.append(BacktestExecutionEvent(
                    order.signal_date, d, s, side, weight,
                    "retry_scheduled" if retry else "blocked_final", reason, retry,
                ))
        for signal in sorted(signals.get(d, ()), key=lambda x: x.symbol):
            s = signal.symbol
            if s in pending:
                previous, weight, _ = pending.pop(s)
                events.append(BacktestExecutionEvent(
                    previous.signal_date, d, s, "target", weight, "superseded",
                    f"replaced by newer target signal from {d.isoformat()}",
                ))
            if next_day:
                order = orders[d, s]
                if order.quantity_delta:
                    pending[s] = order, signal.target_weight, i+1
        actual = result.closing_opening_orders[d]
        if (actual or pending) and actual != tuple(
            PendingOpeningOrder(pending[s][0], next_day) for s in sorted(pending)
        ):
            raise ValueError("invalid pending ETF orders")
    if events != result.execution_events or expected != [
        (x.signal_date, x.trade_date, x.symbol, x.quantity if x.side == "buy" else -x.quantity)
        for x in result.trades
    ]:
        raise ValueError("ETF fills or rejections differ from the first eligible opening")


def reconcile(t, result, *, shadow=False, leg_type=Leg):
    """Rebuild each leg, including record-date rights and the close on which cash is usable."""
    bps, delay = MODES[t.mode]
    indices = {d: i for i, d in enumerate(t.calendar)}
    legs = {s: leg_type() for s in m.SYMBOLS}
    rights = {x.event: x for x in result.research_dividends}
    positions = group(result.positions, "trade_date")
    trades = group(result.trades, "trade_date")
    orders = {(o.signal_date, o.symbol): o for o in result.frozen_opening_orders}
    signals = group(t.signals, "signal_date")
    record = group(t.events, "record_date")
    ex = group(t.events, "ex_date")
    pay = group(t.events, "payment_date")
    if (
        len(t.days) != len(result.equity_curve) or t.days != t.calendar[:len(t.days)]
        or len(orders) != len(result.frozen_opening_orders) or set(rights) != set(t.events)
        or len(rights) != len(result.research_dividends)
        or (positions.keys() | trades.keys()) - set(t.days)
        or result.initial_cash != m.CASH
    ):
        raise ValueError("inconsistent calendar, orders or dividend universe")
    verify_timeline(t, result, orders, signals, delay)
    cash, locked, fills, isolated = m.CASH, set(), set(), []
    for i, point in enumerate(result.equity_curve):
        d = t.days[i]
        for x in ex[d]:
            legs[x.symbol].receivable += rights[x].net
            legs[x.symbol].stats["income"] += rights[x].net
        available = cash
        for trade in trades[d]:
            key = trade.signal_date, trade.symbol
            if key in fills or key not in locked:
                raise ValueError("duplicate or unlocked ETF fill")
            fills.add(key)
            order = orders[key]
            gap = i-indices[order.execution_date]-(delay if trade.side == "sell" else 0)
            change = legs[trade.symbol].fill(trade, order, t.bars[trade.symbol][i], bps, gap)
            if trade.side == "buy":
                available += change
            cash += change
            if trade.cash_after != cash or cash < 0 or available < 0:
                raise ValueError("trade used unsettled cash")
            if shadow and m.CASH+legs[m.STOCK].flow < 0:
                raise ValueError("unfunded equity-only trade")
        for x in record[d]:
            q = legs[x.symbol].quantity
            item = rights[x]
            if (
                q != item.eligible_quantity or money(q*x.cash_per_share) != item.gross
                or item.assumed_tax != 0
            ):
                raise ValueError("incorrect ETF entitlement")
        for x in pay[d]:
            legs[x.symbol].flow += rights[x].net
            legs[x.symbol].receivable -= rights[x].net
            cash += rights[x].net
        expected, value, due = [], D(), D()
        for s, leg in legs.items():
            bar = t.bars[s][i]
            if bar.trade_date != d or bar.symbol != s:
                raise ValueError("incorrect per-asset calendar")
            px = bar.close
            mv = px*leg.quantity
            if leg.quantity:
                expected.append((s, leg.quantity, px, mv))
            value += mv
            due += leg.receivable
            leg.stats["end_value"] = mv
            leg.stats["invested_days"] += int(mv > 0)
            leg.stats["sum_exposure"] += mv/point.total_equity
            if shadow and s == m.STOCK:
                liquid = m.CASH+leg.flow
                if liquid < 0:
                    raise ValueError("unfunded equity-only shadow")
                isolated.append(EquitySnapshot(
                    d, liquid, mv, liquid+mv+leg.receivable, leg.receivable,
                ))
        if (
            [(p.symbol, p.quantity, p.close, p.market_value) for p in positions[d]] != expected
            or EquitySnapshot(d, cash, value, cash+value+due, due) != point
        ):
            raise ValueError("inconsistent closing equity or holdings")
        if i+1 < len(t.calendar):
            available = cash
            for signal in sorted(signals[d], key=lambda z: z.symbol):
                s = signal.symbol
                order = orders[d, s]
                if order.execution_date != t.calendar[i+1]:
                    raise ValueError("incorrect next session")
                locked.add((d, s))
                available -= legs[s].lock(
                    order, signal.target_weight, point.total_equity, t.bars[s][i].close,
                    available, bps,
                )
                if available < 0:
                    raise ValueError("overcommitted ETF opening cash")
    if (
        orders.keys() != locked
        or result.final_equity != result.equity_curve[-1].total_equity
        or result.total_return != result.final_equity/m.CASH-1
    ):
        raise ValueError("invalid terminal account")
    for leg in legs.values():
        stats = leg.stats
        stats["pnl"] = leg.flow+leg.receivable+stats["end_value"]
        stats["exposure"] = stats.pop("sum_exposure")/len(t.days)
        stats["unfilled"] = stats["orders"]-stats["buy"]-stats["sell"]
    if sum(leg.stats["pnl"] for leg in legs.values()) != result.final_equity-m.CASH:
        raise ValueError("per-asset profit does not reconcile")
    return {s: leg.stats for s, leg in legs.items()}, isolated
