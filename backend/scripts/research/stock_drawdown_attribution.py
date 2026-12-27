"""Ex-post stock P&L reconstruction against a continuous account's daily closes."""

from collections import defaultdict
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from app.backtest import BacktestResult
from scripts.research.replay_dynamic_stock_pool import digest
from scripts.research.stock_exposure_attribution import session_legs

CENT = Decimal("0.01")


@dataclass(frozen=True)
class Contribution:
    market_change: Decimal
    net_sales: Decimal
    fees: Decimal
    slippage: Decimal
    dividend: Decimal

    @property
    def pnl(self):
        # net_sales uses actual prices, so already includes adverse slippage.
        return self.market_change + self.net_sales - self.fees + self.dividend


def worst_interval(points):
    """Most recent equal peak, first deepest trough, first subsequent recovery."""
    if not points or any(p.total_equity <= 0 for p in points):
        raise ValueError("expected positive closing equity")
    peak = points[0]
    worst = Decimal()
    start = end = None
    for p in points:
        if p.total_equity >= peak.total_equity:
            peak = p
        drawdown = p.total_equity / peak.total_equity - 1
        if drawdown < worst:
            start, end, worst = peak, p, drawdown
    if start is None:
        return None
    recovery = next(
        (
            p.trade_date
            for p in points
            if p.trade_date > end.trade_date and p.total_equity >= start.total_equity
        ),
        None,
    )
    return (start.trade_date, end.trade_date), recovery


def day_contributions(before, after, trades, events, tax):
    """Cash credits belong to prior-close owners, even if sold on the ex date."""
    changes, sales, fees, slippage = (defaultdict(Decimal) for _ in range(4))
    for t in trades:
        if t.side not in {"buy", "sell"} or t.quantity <= 0:
            raise ValueError("invalid stock fill")
        s = t.symbol
        shares = Decimal(t.quantity if t.side == "buy" else -t.quantity)
        changes[s] += shares
        sales[s] -= shares * t.fill_price
        fees[s] += t.commission
        slippage[s] += shares * (t.fill_price - t.reference_price)
    result = {}
    for s in sorted(before.keys() | after.keys() | changes.keys()):
        opening = before[s].quantity if s in before else 0
        closing = after[s].quantity if s in after else 0
        dividend = Decimal()
        if opening and s in events:
            event = events[s]
            if event.kind not in {"bonus_share", "cash_dividend", "mixed"}:
                raise ValueError("unrecognized distribution")
            gross = (opening * event.cash_per_share).quantize(CENT, ROUND_HALF_UP)
            dividend = gross - (gross * tax).quantize(CENT, ROUND_HALF_UP)
            changes[s] += opening * event.extra_shares
        if opening + changes[s] != closing:
            raise ValueError(f"unreconciled quantity for {s}")
        change = (after[s].market_value if s in after else Decimal()) - (
            before[s].market_value if s in before else Decimal()
        )
        result[s] = Contribution(change, sales[s], fees[s], slippage[s], dividend)
    return result


def reconcile(result: BacktestResult, events, tax):
    """Fail rather than attributing a partial or internally inconsistent ledger."""
    positions = defaultdict(dict)
    trades = defaultdict(list)
    for p in result.positions:
        section = positions[p.trade_date]
        if p.symbol in section or p.quantity <= 0 or p.market_value != p.quantity * p.close:
            raise ValueError("invalid closing stock position")
        section[p.symbol] = p
    for t in result.trades:
        trades[t.trade_date].append(t)
    cash = equity = result.initial_cash
    previous = {}
    daily = {}
    last = None
    for point in result.equity_curve:
        day = point.trade_date
        if last is not None and day <= last:
            raise ValueError("duplicated or unsorted account date")
        current = positions.pop(day, {})
        pnl = day_contributions(previous, current, trades.pop(day, []), events.get(day, {}), tax)
        if (
            point.dividend_receivable
            or sum(p.market_value for p in current.values()) != point.market_value
        ):
            raise ValueError(f"unreconciled closing marks on {day}")
        if cash + sum(p.net_sales - p.fees + p.dividend for p in pnl.values()) != point.cash:
            raise ValueError(f"unreconciled stock cash on {day}")
        if (
            point.total_equity != point.cash + point.market_value
            or equity + sum(p.pnl for p in pnl.values()) != point.total_equity
        ):
            raise ValueError(f"unreconciled account value on {day}")
        daily[day] = pnl
        cash, equity, previous, last = point.cash, point.total_equity, current, day
    if positions or trades:
        raise ValueError("stock activity outside the equity calendar")
    return daily


def interval_report(points, daily, industries, interval):
    """Attribute (start, end]. Use each account's own equity on the common start day."""
    start, end = interval
    by_date = {p.trade_date: p for p in points}
    if start not in by_date or end not in by_date or start >= end:
        raise ValueError("invalid attribution interval")
    opening = by_date[start].total_equity
    closing = by_date[end].total_equity
    net = defaultdict(Decimal)
    sector = defaultdict(Decimal)
    fees = slippage = dividends = Decimal()
    exposures = []
    sessions = []
    for day, section in daily.items():
        if not start < day <= end:
            continue
        point = by_date[day]
        exposures.append(point.market_value / point.total_equity)
        change = Decimal()
        for symbol, p in section.items():
            net[symbol] += p.pnl
            sector[industries.get(day, {}).get(symbol) or "unknown"] += p.pnl
            fees += p.fees
            slippage += p.slippage
            dividends += p.dividend
            change += p.pnl
        sessions.append((day, change))
    loss = closing - opening
    if sum(net.values(), Decimal()) != loss or sum(sector.values(), Decimal()) != loss:
        raise ValueError("unreconciled peak-to-trough contributions")

    def breakdown(values):
        ordered = sorted(values.items(), key=lambda x: (x[1], x[0]))
        worst = [(k, v) for k, v in ordered if v < 0][:5]
        return dict(
            count=len(values),
            negative=sum(v < 0 for _, v in ordered),
            worst=[dict(key=k, pnl=v, contribution=v / opening) for k, v in worst],
            other_net=loss - sum((v for _, v in worst), Decimal()),
            gains=sum((v for _, v in ordered if v > 0), Decimal()),
            losses=sum((v for _, v in ordered if v < 0), Decimal()),
        )

    return dict(
        start=start,
        end=end,
        sessions=len(sessions),
        start_equity=opening,
        end_equity=closing,
        net_pnl=loss,
        net_return=closing / opening - 1,
        fees=fees,
        slippage=slippage,
        net_dividends=dividends,
        gross_before_costs_and_dividends=loss + fees + slippage - dividends,
        mean_close_exposure=sum(exposures, Decimal()) / len(exposures),
        symbols=breakdown(net),
        industries=breakdown(sector),
        worst_days=sorted(sessions, key=lambda x: (x[1], x[0]))[:5],
    )


def attribution(result, inputs, tax, reference=None, *, include_legs=False, include_symbols=False):
    points = result.equity_curve
    daily = reconcile(result, inputs.events, tax)
    interval = worst_interval(points)
    own = None
    if interval:
        span, recovery = interval
        own = interval_report(points, daily, inputs.industries, span)
        own["recovered_on"] = recovery
    common = interval_report(points, daily, inputs.industries, reference) if reference else None
    report = dict(
        matched_days=len(daily),
        own=own,
        reference=common,
        ledger_sha256=digest([(d, sorted(day.items())) for d, day in daily.items()]),
    )
    if include_legs or include_symbols:
        by_symbol = {} if include_symbols else None
        report["legs"] = session_legs(result, inputs, daily, by_symbol=by_symbol)
        if by_symbol is not None:
            report["symbol_legs"] = by_symbol
        report["suspended_with_quote"] = sum(
            (symbol, day) in inputs.suspended_days and (symbol, day) in inputs.quotes
            for day, entries in daily.items() for symbol in entries
        )
    return report
