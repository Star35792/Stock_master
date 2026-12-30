"""One previous-close cash reservation for stock and domestic equity ETF orders."""

from collections import Counter
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal as D
from functools import lru_cache

from app.backtest.cash_fees import Brokerage, CashCosts, research_costs
from app.market.cash_trading import LOT, MAX_ORDER, quantity_rejection
from scripts.research import mixed_candidate_queue as rank
from scripts.research.mixed_account_market import asset

VERSION = "mixed_close_reservations_v1"
SEATS, SEAT = 8, D("0.125")
SYMBOL, INDUSTRY = D(".20"), D(".40")
ZERO = D()
TARIFFS = tuple(research_costs(stress=s) for s in (False, True))
HUAXIN = tuple(
    CashCosts(
        stock=Brokerage(D("0.00013"), D("1"), bundled=not stress),
        fund=Brokerage(D("0.00005"), D("0.5"), bundled=not stress),
        impact_bps=D(50 if stress else 15),
    )
    for stress in (False, True)
)


def cost_model(stress, tariffs):
    if (
        type(stress) is not bool or type(tariffs) is not tuple or len(tariffs) != 2
        or not isinstance(tariffs[0], CashCosts) or not isinstance(tariffs[1], CashCosts)
    ):
        raise ValueError("expected a fee scenario and two immutable cash cost models")
    return tariffs[stress]


@lru_cache(maxsize=65536)
def _priced(costs, s, day, side, price, n):
    return costs.quote(asset(s), day, side, price, n)


def _cached_quote(stress, s, day, side, price, n):
    """The frozen precision witness reads the original warm quote before tick-scale repair."""
    return _priced(TARIFFS[stress], s, day, side, price, n)


_cached_quote.cache_clear = _priced.cache_clear
_cached_quote.cache_info = _priced.cache_info


def quote(stress, s, day, side, price, n, *, tariffs=TARIFFS):
    """Cache fee arithmetic only. Decimal equality ignores the input's number of places."""
    if not isinstance(price, D) or not price.is_finite() or type(n) is not int:
        raise ValueError("invalid price or quantity")
    result = _priced(cost_model(stress, tariffs), s, day, side, price, n)
    if result.fill_price is price or result.fill_price.same_quantum(price):
        return result
    return replace(result, fill_price=price)


@dataclass(frozen=True, slots=True)
class Order:
    signal: date
    symbol: str
    quantity: int
    limit: D
    reserve: D
    second: bool


@dataclass(frozen=True, slots=True)
class Target:
    shares: int
    weight: D


@dataclass(frozen=True, slots=True)
class SeatBudget:
    """Close-time limits for a single book. Price drift alone never forces a sale."""

    seats: int = SEATS
    weight: D = SEAT

    def __post_init__(self):
        if (
            type(self.seats) is not int or not 1 <= self.seats <= SEATS
            or not isinstance(self.weight, D) or not self.weight.is_finite()
            or not ZERO < self.weight <= SYMBOL
        ):
            raise ValueError("invalid seat count or single-stock budget")
        numerator, denominator = self.weight.as_integer_ratio()
        if self.seats * numerator > denominator:
            raise ValueError("aggregate seat budget exceeds equity")

    def available(self, cash, equity, invested):
        if self == DEFAULT_BUDGET:
            return cash  # Keep legacy reservations unchanged.
        return min(cash, max(ZERO, equity * (self.seats * self.weight) - invested))


DEFAULT_BUDGET = SeatBudget()


def buy(stress, s, day, limit, available, cap=MAX_ORDER, *, tariffs=TARIFFS):
    """Largest complete lot whose own worst-case fees fit. No debit may round upwards later."""
    if available <= 0 or cap < LOT:
        return 0, ZERO
    quantity = min(int(available//limit), cap, MAX_ORDER)//LOT*LOT
    while quantity:
        cost = -quote(stress, s, day, "buy", limit, quantity, tariffs=tariffs).cash_change
        if cost <= available:
            return quantity, cost
        quantity -= LOT
    return 0, ZERO


def targets(
    market, name, queue, holdings, equity, stress, audit, *, multipliers=None, tariffs=TARIFFS,
):
    """Ideal seats. Actual reservations below retain unsold inventory in all constraints."""
    if multipliers is None:
        multipliers = {}
    elif (
        not isinstance(multipliers, dict) or not multipliers.keys() <= {p.symbol for p in queue}
        or any(not isinstance(v, D) or not v.is_finite() or not ZERO < v <= 1
               for v in multipliers.values())
    ):
        raise ValueError("invalid per-security seat multiplier")
    selected = {}
    assigned = Counter()
    for pick in rank.prioritize(name, queue, holdings):
        if len(selected) >= SEATS:
            break
        s = pick.symbol
        if pick.industry != market.industry(s):
            raise ValueError("industry changed before decision")
        up, _ = market.reservation(s)
        if up is None:
            audit["not_buyable"] += 1
            continue
        weight = SEAT*rank.scale(name, pick)*multipliers.get(s, rank.ONE)
        room = equity*INDUSTRY-assigned[pick.industry]
        budget = min(equity*weight, room)
        if budget <= 0:
            audit["industry_full"] += 1
            continue
        held = holdings.get(s, 0)
        close = market.mark(s)
        if held*close > budget:
            # A single sale may include the full odd remainder, leaving whole lots.
            total = int(budget//close)//LOT*LOT
            exposure = total*close
        else:
            extra, debit = buy(stress, s, market.day, up, budget-held*close, tariffs=tariffs)
            total = held+extra
            exposure = held*close+debit
        if not total:
            audit["industry_full" if budget < equity*weight else "unaffordable"] += 1
            continue
        selected[s] = Target(total, weight)
        assigned[pick.industry] += exposure
    audit["decisions"] += 1
    audit["selected"] += len(selected)
    return selected


def freeze(
    market, plan, holdings, prices, equity, cash, stress, audit, *, second=False,
    invalidated=frozenset(), retry=None, tariffs=TARIFFS, budget=DEFAULT_BUDGET,
):
    """Freeze actual share quantities using this close only. A sell cannot finance any buy."""
    if (
        type(budget) is not SeatBudget
        or cash < 0 or equity <= 0 or len(holdings) > budget.seats or len(plan) > budget.seats
        or any(q <= 0 for q in holdings.values())
        or any(not 0 < t.weight <= budget.weight or t.shares <= 0 for t in plan.values())
    ):
        raise ValueError("inconsistent capital, seat or share budget")
    if retry is None:
        retry = {}
    if (retry and not second) or any(
        type(n) is not int or not 0 < n <= holdings.get(s, 0) for s, n in retry.items()
    ):
        raise ValueError("unverified failed sell quantity")
    d = market.day
    allocated = Counter()
    orders = []
    projected = set(holdings)
    available = cash
    for s, n in sorted(holdings.items()):
        allocated[market.industry(s)] += prices[s]*n
        keep = plan[s].shares if s in plan else 0
        if keep >= n or s in invalidated:
            continue
        if second and retry.get(s) != n-keep:
            continue
        _, floor = market.reservation(s)
        if floor is None:
            audit["cannot_sell"] += 1
            continue
        sold = n-keep
        if quantity_rejection("sell", sold, held=n, sellable=n):
            raise ValueError("invalid exit or odd-lot remainder")
        # A very small odd lot can cost more to sell than its proceeds.
        fee = max(ZERO, -quote(stress, s, d, "sell", floor, sold, tariffs=tariffs).cash_change)
        if fee > available:
            audit["sale_fee_unfunded"] += 1
            continue
        orders.append(Order(d, s, -sold, floor, fee, second))
        available -= fee

    # A smaller total budget includes the existing book, even pending sales.
    room_left = budget.available(available, equity, sum(allocated.values(), ZERO))
    for s, target in plan.items():
        held = holdings.get(s, 0)
        if target.shares <= held or s in invalidated:
            continue
        if not held and len(projected) >= budget.seats:
            audit["awaiting_sale"] += 1
            continue
        up, _ = market.reservation(s)
        if up is None:
            audit["purchase_not_permitted"] += 1
            continue
        industry = market.industry(s)
        value = prices[s]*held if held else ZERO
        room = min(
            equity*target.weight-value, equity*SYMBOL-value,
            equity*INDUSTRY-allocated[industry], room_left,
        )
        n, debit = buy(stress, s, d, up, room, target.shares-held, tariffs=tariffs)
        if not n:
            audit["limited_cash_or_capacity"] += 1
            continue
        if quantity_rejection("buy", n, held=held, sellable=held) or debit > room:
            raise ValueError("purchase exceeds cash or industry limit")
        orders.append(Order(d, s, n, up, debit, second))
        allocated[industry] += debit
        projected.add(s)
        room_left -= debit
        available -= debit
    if (
        len(orders) != len({o.symbol for o in orders}) or available < 0
        or sum((o.reserve for o in orders), ZERO) != cash-available
    ):
        raise ValueError("overlapping or unfunded frozen orders")
    audit["orders"] += len(orders)
    audit["second_orders"] += len(orders) if second else 0
    return tuple(orders)


def execute(market, order, held, stress, blocked, *, tariffs=TARIFFS):
    """No price, quantity, membership or funding changes are made at the open."""
    s = order.symbol
    if s in blocked:
        return None, "action_or_halt"
    if not market.listed(s):
        return None, "outside_listing"
    auction, source = market.auction(s)
    if auction is None:
        return None, source
    side = "buy" if order.quantity > 0 else "sell"
    n = abs(order.quantity)
    rejection = auction.rejection(
        signal=order.signal, side=side, quantity=n, held=held, sellable=held, limit=order.limit,
    )
    if rejection:
        return None, rejection
    q = quote(stress, s, market.day, side, auction.opening, n, tariffs=tariffs)
    if -q.cash_change > order.reserve:
        raise ValueError("actual debit exceeds the previous close reservation")
    return q, source
