"""Ex-post exposure and composition effects, linked to actual net equity differences."""

from collections import defaultdict
from datetime import date
from decimal import Decimal, localcontext
from typing import NamedTuple


class Session(NamedTuple):
    day: date
    before: Decimal
    after: Decimal
    prior_value: Decimal
    overnight_pnl: Decimal
    invested_open: Decimal
    intraday_pnl: Decimal
    fees: Decimal
    slippage: Decimal

    def verify(self):
        if min(self.before, self.after) <= 0 or min(self.prior_value, self.invested_open) < 0:
            raise ValueError("invalid exposure or equity")
        if (not self.prior_value and self.overnight_pnl) or (
            not self.invested_open and self.intraday_pnl
        ):
            raise ValueError("profit without exposure")
        if (
            self.after - self.before
            != self.overnight_pnl + self.intraday_pnl - self.fees - self.slippage
        ):
            raise ValueError(f"unreconciled session P&L on {self.day}")


class HoldingLegs(NamedTuple):
    prior_value: Decimal
    overnight_pnl: Decimal
    invested_open: Decimal
    intraday_pnl: Decimal


def session_legs(result, inputs, daily, *, by_symbol=None):
    """Use only after the quantity, cash, dividend and equity ledger reconciles."""
    positions = defaultdict(dict)
    trades = defaultdict(list)
    for position in result.positions:
        positions[position.trade_date][position.symbol] = position
    for fill in result.trades:
        trades[fill.trade_date].append(fill)
    previous = {}
    equity = result.initial_cash
    sessions = []
    for point in result.equity_curve:
        day = point.trade_date
        current = positions[day]
        actions = inputs.events.get(day, {})
        ledger = daily[day]
        if by_symbol is not None:
            by_symbol[day] = {}
        old_open = new_open = net_buys = Decimal()
        for trade in trades[day]:
            key = trade.symbol, day
            quote = inputs.quotes.get(key)
            if (
                quote is None
                or key in inputs.suspended_days
                or key in inputs.marks
                or quote.open != trade.reference_price
            ):
                raise ValueError("fill differs from the trusted opening quote")
            sign = 1 if trade.side == "buy" else -1
            net_buys += sign * trade.quantity * trade.reference_price
        for symbol in sorted(previous.keys() | current.keys()):
            key = symbol, day
            quote = inputs.quotes.get(key)
            old, new = previous.get(symbol), current.get(symbol)
            if quote is None:
                if (
                    not old
                    or not new
                    or symbol in actions
                    or new.close != old.close
                    or (key not in inputs.suspended_days and key not in inputs.marks)
                ):
                    raise ValueError(f"missing opening mark on {day} for {symbol}")
                price = old.close
            else:
                price = quote.open
                if new and new.close != quote.close:
                    raise ValueError("position differs from closing quote")
            if not price or price <= 0:
                raise ValueError("invalid opening mark")
            multiplier = 1 + actions[symbol].extra_shares if old and symbol in actions else 1
            opening = old.quantity * multiplier * price if old else Decimal()
            invested = new.quantity * price if new else Decimal()
            old_open += opening
            new_open += invested
            if by_symbol is not None:
                start = old.market_value if old else Decimal()
                end = new.market_value if new else Decimal()
                by_symbol[day][symbol] = HoldingLegs(
                    start, opening + ledger[symbol].dividend - start, invested, end - invested
                )
        if new_open - old_open != net_buys:
            raise ValueError("unreconciled opening holdings and fills")
        prior = sum((p.market_value for p in previous.values()), Decimal())
        # Cash is credited at close. Pair it with the overnight price adjustment
        # for attribution only, without making it available for opening orders.
        dividends = sum((p.dividend for p in ledger.values()), Decimal())
        session = Session(
            day,
            equity,
            point.total_equity,
            prior,
            old_open + dividends - prior,
            new_open,
            point.market_value - new_open,
            sum((p.fees for p in ledger.values()), Decimal()),
            sum((p.slippage for p in ledger.values()), Decimal()),
        )
        session.verify()
        sessions.append(session)
        equity, previous = point.total_equity, current
    return sessions


def leg_effect(principal_a, pnl_a, equity_a, principal_b, pnl_b, equity_b):
    """Scale both legs down to their smaller exposure. Never impute a cash-only return."""
    a = principal_a / equity_a
    b = principal_b / equity_b
    matched = min(a, b)
    rate_a = pnl_a / principal_a if principal_a else Decimal()
    rate_b = pnl_b / principal_b if principal_b else Decimal()
    # Sensitivity: split the interaction equally instead of valuing all
    # excess exposure at the more invested account's rate. If a side has no
    # holdings, its unobserved rate must never be supplied by a proxy.
    interaction = abs(b - a) * (rate_b - rate_a) / 2 if matched else Decimal()
    return (
        matched * (rate_b - rate_a),
        (b - matched) * rate_b - (a - matched) * rate_a,
        interaction,
    )


def daily_effect(a, b):
    overnight = leg_effect(
        a.prior_value, a.overnight_pnl, a.before, b.prior_value, b.overnight_pnl, b.before
    )
    intraday = leg_effect(
        a.invested_open, a.intraday_pnl, a.before, b.invested_open, b.intraday_pnl, b.before
    )
    terms = dict(
        overnight_mix=overnight[0],
        overnight_exposure=overnight[1],
        intraday_mix=intraday[0],
        intraday_exposure=intraday[1],
        fees=a.fees / a.before - b.fees / b.before,
        slippage=a.slippage / a.before - b.slippage / b.before,
    )
    return terms, overnight[2] + intraday[2]


def link_weights(base, trial, a, b):
    """Prefix and suffix products telescope to ratios of observed equities."""
    return (
        (a.before / base[0].before) * (trial[-1].after / b.after),
        (b.before / trial[0].before) * (base[-1].after / a.after),
    )


def linked_effects(base, trial):
    """Link each daily effect in both directions, with the period's own start and end NAV."""
    if not base or not trial:
        raise ValueError("empty exposure comparison")
    with localcontext() as ctx:
        ctx.prec = 48
        effects = defaultdict(Decimal)
        forward = reverse = adjustment = Decimal()
        prev_a, prev_b = base[0].before, trial[0].before
        last = None
        for a, b in zip(base, trial, strict=True):
            if (
                a.day != b.day
                or (last is not None and a.day <= last)
                or prev_a != a.before
                or prev_b != b.before
            ):
                raise ValueError("unpaired sessions or discontinuous equity")
            a.verify()
            b.verify()
            terms, interaction = daily_effect(a, b)
            ab, ba = link_weights(base, trial, a, b)
            adjustment += interaction * (ab + ba) / 2
            for name, value in terms.items():
                effects[name] += value * (ab + ba) / 2
            forward += sum(terms.values()) * ab
            reverse += sum(terms.values()) * ba
            prev_a, prev_b, last = a.after, b.after, a.day
        delta = trial[-1].after / trial[0].before - base[-1].after / base[0].before
        if any(
            abs(value - delta) > Decimal("1e-36")
            for value in (forward, reverse, sum(effects.values()))
        ):
            raise ValueError("linked effects differ from compounded return delta")
        mix = effects["overnight_mix"] + effects["intraday_mix"]
        exposure = effects["overnight_exposure"] + effects["intraday_exposure"]
        return dict(
            first=base[0].day,
            last=base[-1].day,
            sessions=len(base),
            net_delta=delta,
            mix=mix,
            exposure=exposure,
            midpoint_mix=mix + adjustment,
            midpoint_exposure=exposure - adjustment,
            costs=effects["fees"] + effects["slippage"],
            components=dict(effects),
        )
