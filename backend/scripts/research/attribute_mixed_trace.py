"""Reconcile realized cash flows and open ETF claims on a completed research book."""

from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal as D, DecimalException, localcontext
from types import SimpleNamespace

from app.market.cash_trading import quantity_rejection
from scripts.research import mixed_account_market as venue, mixed_cash_account as account
from scripts.research.industry_etf_signals import INDUSTRIES, MARKET_SHA256
from scripts.research.mixed_etf_actions import Ledger

VERSION = "mixed_trace_attribution_v1"
BASE, END = date(2025, 12, 31), date(2026, 6, 30)
ZERO = D()


def _amount(value):
    if not isinstance(value, (str, D)) or not (n := D(value)).is_finite():
        raise ValueError("expected a finite decimal amount")
    return n


def _date(value):
    if type(value) is date:
        return value
    d = date.fromisoformat(value)
    if str(d) != value:
        raise ValueError("expected ISO calendar date")
    return d


@dataclass(slots=True)
class _Close:
    day: date
    equity: D
    cash: D
    stock: D
    fund: D
    due: D
    fills: dict = field(default_factory=dict)
    funds: dict = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _Balance:
    quantity: int = 0
    value: D = ZERO
    due: D = ZERO
    paid: D = ZERO


def _read(row, market):
    trace = row["trace"]
    daily, fills = trace["daily"], trace["fills"]
    digest = account.replay.digest
    if (
        "blocked" in row or type(row["stress"]) is not bool
        or not daily or row["observations"] != len(daily) or row["trades"] != len(fills)
        or digest([line[1] for line in daily]) != row["equity_sha256"]
        or digest(fills) != row["fills_sha256"]
        or digest(trace["stock"]) != row["stock_actions"]
        or digest(trace["fund"]) != row["fund_actions"]
    ):
        raise ValueError("incomplete or changed cash account")
    closes = []
    for stamp, *values in daily:
        c = _Close(_date(stamp), *map(_amount, values))
        if (
            len(values) != 5 or min(c.cash, c.stock, c.fund, c.due) < 0 or c.equity <= 0
            or c.equity != c.cash+c.stock+c.fund+c.due
        ):
            raise ValueError("unbalanced daily close")
        closes.append(c)
    first, last = closes[0], closes[-1]
    start = market.days.index(first.day)
    if (
        [c.day for c in closes] != list(market.days[start:start+len(closes)])
        or first.equity != account.INITIAL or first.cash != account.INITIAL
        or last.cash != _amount(row["cash"]) or last.equity != _amount(row["final"])
    ):
        raise ValueError("changed calendar or opening/closing balances")
    return closes


def _trades(row, closes):
    index = {c.day: i for i, c in enumerate(closes)}
    fees = dict.fromkeys(account.FEES, ZERO)
    last = 0
    cash = stock_cash = ZERO
    for signal, day, s, n, limit, px, cost, change, after, _, _second in row["trace"]["fills"]:
        day = _date(day)
        i = index[day]
        if (
            i < last or not i or closes[i-1].day != _date(signal)
            or type(n) is not int or not n or s in closes[i].fills
        ):
            raise ValueError("duplicate, unordered or non-adjacent fill")
        if last != i:
            cash = closes[i-1].cash
            last = i
        side = "buy" if n > 0 else "sell"
        q = account.orders.quote(row["stress"], s, day, side, _amount(px), abs(n))
        cash += q.cash_change
        if (
            q.amount <= 0 or (q.fill_price-_amount(limit))*n > 0
            or q.total_cost != _amount(cost) or q.cash_change != _amount(change)
            or cash < 0 or cash != _amount(after)
        ):
            raise ValueError("invalid fill, cost or available cash")
        closes[i].fills[s] = (n, q)
        for fee in fees:
            fees[fee] += getattr(q, fee)
        if s not in INDUSTRIES:
            stock_cash += q.cash_change
    stock = row["trace"]["stock"]
    net = _amount(row["stock_gross"])-_amount(row["tax"])
    if (
        fees != {k: _amount(v) for k, v in row["fees"].items()}
        or sum(fees.values(), ZERO) != _amount(row["friction"])
        or net != _amount(stock["net_cash"]) or _amount(stock["receivable"])
        or stock_cash+net+closes[-1].stock != _amount(row["stock_pnl"])
    ):
        raise ValueError("unreconciled account costs or stock contribution")


def _bar(market, s, day):
    bar = market.bars.get((s, day))
    if (
        day < market.listings[s] or bar is None or (bar.symbol, bar.trade_date) != (s, day)
        or not venue.asset(s).valid_price(bar.close)
    ):
        raise ValueError(f"unverified ETF price for {s} on {day}")
    return bar


def _replay(s, market, closes, terminal):
    # Isolate each issuer's payments without guessing their allocation from the total.
    ledger = Ledger(SimpleNamespace(
        days=market.days, listings={s: market.listings[s]}, bars=market.bars,
        events={k: e for k, e in market.events.items() if k[0] == s},
        suspended=frozenset(k for k in market.suspended if k[0] == s),
    ))
    held, price = {}, ZERO
    for c in closes:
        d = c.day
        blocked = ledger.open(d, held)
        if s in c.fills:
            n, q = c.fills[s]
            old = held.get(s, 0)
            if (
                s in blocked or quantity_rejection(q.side, abs(n), held=old, sellable=old)
                or q.fill_price != _bar(market, s, d).open
            ):
                raise ValueError(f"invalid ETF opening fill for {s} on {d}")
            held[s] = old+n
        paid = ledger.close(d, held)
        units = held.get(s, 0)
        if not units:
            price = ZERO
        elif (s, d) not in market.suspended:
            price = _bar(market, s, d).close
        elif not price:
            raise ValueError("suspension without a preceding mark")
        c.funds[s] = _Balance(units, price*units, ledger.receivable, paid)
    if units:
        terminal[s] = units, price
    return ledger.summary()


def _reconcile(row, market, closes):
    terminal = {}
    summaries = [_replay(s, market, closes, terminal) for s in INDUSTRIES]
    trace = row["trace"]
    for c in closes:
        if (
            sum(b.value for b in c.funds.values()) != c.fund
            or sum(b.due for b in c.funds.values()) != c.due
        ):
            raise ValueError(f"unreconciled ETF value or receivable on {c.day}")
    if (
        terminal != {s: (n, _amount(px)) for s, (n, px) in trace["holdings"].items()
                     if s in INDUSTRIES}
        or any(sum(a[k] for a in summaries) != trace["fund"][k]
               for k in ("unpaid", "recorded", "cash_events", "splits", "merges"))
        or any(trace["fund"][k] != row[k] for k in ("splits", "merges"))
        or _amount(trace["fund"]["receivable"]) != closes[-1].due
        or _amount(trace["fund"]["cash_paid"]) != _amount(row["fund_paid"])
    ):
        raise ValueError("unreconciled ETF actions or terminal inventory")


def _fund(s, before, days):
    start = before.funds[s] if before else _Balance()
    end = days[-1].funds[s]
    buys = sells = held = 0
    bought = sold = cost = paid = exposure = ZERO
    spans = []
    for i, c in enumerate(days):
        b = c.funds[s]
        if b.quantity:
            held += 1
            exposure += b.value/c.equity
            if i == 0 or not days[i-1].funds[s].quantity:
                spans.append([str(c.day), str(c.day)])
            else:
                spans[-1][1] = str(c.day)
        paid += b.paid
        if s in c.fills:
            n, q = c.fills[s]
            if n > 0:
                buys += 1
                bought += q.amount
            else:
                sells += 1
                sold += q.amount
            cost += q.total_cost
    return dict(
        industry=INDUSTRIES[s], start_units=start.quantity, end_units=end.quantity,
        start_value=start.value, end_value=end.value, start_due=start.due, end_due=end.due,
        buys=buys, sells=sells, trade_days=buys+sells, buy_amount=bought, sell_amount=sold,
        cost=cost, cash_paid=paid, avg_weight=exposure/len(days), held_days=held, spans=spans,
        first_held=spans[0][0] if spans else None, last_held=spans[-1][1] if spans else None,
        pnl=end.value+end.due-start.value-start.due+sold-bought-cost+paid,
    )


def _period(days, before=None):
    start = before or days[0]
    total = days[-1].equity-start.equity
    funds = {s: _fund(s, before, days) for s in INDUSTRIES}
    net = sum(v["pnl"] for v in funds.values())
    return dict(
        start=str(start.day), end=str(days[-1].day), sessions=len(days),
        start_equity=start.equity, end_equity=days[-1].equity,
        total_pnl=total, fund_pnl=net, stock_pnl=total-net, funds=funds,
        fund_paid=sum(v["cash_paid"] for v in funds.values()),
        fund_cost=sum(v["cost"] for v in funds.values()),
        stock_cost=sum((q.total_cost for c in days for s, (_, q) in c.fills.items()
                        if s not in INDUSTRIES), ZERO),
        fund_exposure=sum(c.fund/c.equity for c in days)/len(days),
        stock_exposure=sum(c.stock/c.equity for c in days)/len(days),
    )


def attribute(row, market) -> dict:
    """Attribute one Book.outcome with trace using an already verified industry ETF Market.

    Full includes the first flat close. H1 excludes its base close, including its trading
    costs and distributions, and is absent if either boundary close is unavailable.
    """
    if (
        market.sha256 != MARKET_SHA256 or market.evidence_sha256 != venue.RECEIPTS
        or not market.research_only or market.pit_verified
        or set(market.listings) != INDUSTRIES.keys()
    ):
        raise ValueError("unexpected industry ETF market")
    try:
        with localcontext(prec=28, rounding=ROUND_HALF_EVEN):
            closes = _read(row, market)
            _trades(row, closes)
            _reconcile(row, market, closes)
            full = _period(closes)
            if any(full[k] != _amount(row[k]) for k in (
                "fund_pnl", "stock_pnl", "fund_paid", "fund_exposure",
            )):
                raise ValueError("unreconciled full-period attribution")
            index = {c.day: i for i, c in enumerate(closes)}
            h1 = None
            if BASE in index and END in index:
                i, j = index[BASE], index[END]
                h1 = _period(closes[i+1:j+1], closes[i])
            return dict(version=VERSION, research_only=True, pit_verified=False, full=full, h1=h1)
    except (KeyError, IndexError, TypeError, DecimalException) as exc:
        raise ValueError("incomplete account trace or invalid amount") from exc
