"""Ex-post stock attribution of the first mixed-account experiment. No order changes."""

from collections import defaultdict
from datetime import date
from decimal import Decimal as D
from itertools import product
from typing import NamedTuple

from app.backtest.cash_dividend_tax import CashDividendTaxLedger
from scripts.research import (
    mixed_account_market as venue,
    mixed_candidate_queue as ranks,
    mixed_cash_account as ledger,
    replay_mixed_accounts as study,
)

VERSION = "mixed_stock_attribution_v1"
ARCHIVE = "20261228-1303-mixed-main-board-industry.json.gz"
ARCHIVE_SHA = "265d34578cbca97445d6f32edf6210883ae99bc4f078acb5da5a4e043604c732"
ROWS_SHA = "b5e4a934eb4b78b089f33cd98646d02302b4f8c293078457909562806a37722d"
INPUT_SHA = "910b4a00675da97e21f329a1c08620fa363c4722954ea79d951b94969fd2804a"
CALENDAR = "18ce399837d491f5badaaf19615bc19c9d07264b5fa0117548a1a293519658e3"
START, END = date(2025, 12, 31), date(2026, 6, 30)
WATCH = ("600711.SH", "001203.SZ", "002149.SZ", "002171.SZ")
ZERO = D()
digest = venue.replay.digest


class Point(NamedTuple):
    day: date
    symbol: str
    industry: str
    prior: int
    shares: int
    opening: D
    closing: D
    buys: D
    sales: D
    friction: D
    dividends: D
    tax: D
    equity: D

    @property
    def pnl(self):
        return (
            self.closing-self.opening+self.sales-self.buys-self.friction+self.dividends-self.tax
        )


def _payments(item, waiting, pending):
    # The fiscal right can precede the cash credit. A frozen mark includes that cash.
    earned = {m.symbol: m.gross for m in item.movements if m.gross}
    tax = defaultdict(D)
    for line in item.lines:
        tax[line.symbol] += line.tax
    if (
        sum(earned.values(), ZERO) != item.gross or sum(tax.values(), ZERO) != item.tax
        or earned.keys() & waiting.keys()
    ):
        raise ValueError("unreconciled dividend or per-security FIFO debit")
    paid = waiting | earned
    deferred = {s: paid.pop(s) for s in sorted(paid.keys() & pending)}
    return paid, tax, deferred


class Observer:
    """Keep the original Book and its execution decisions. Retain the same FIFO daily details."""

    def __init__(self, row, funds):
        setup = ledger.Setup(row["name"], row["interval"], 0, row["supplemental"], False)
        self.book = ledger.Book(setup, funds, trace=True)
        self.book.stocks.tax = CashDividendTaxLedger(retain_days=True)
        self.expected = digest(row)
        self.points = []
        self.prior = {}
        self.waiting = {}
        self.fund_paid = ZERO

    def step(self, market, candidates):
        book = self.book
        first, cash = len(book.fills), book.cash
        book.step(market, candidates)
        day = market.day
        if book.failure is not None or book.days[-1] != day:
            raise ValueError(f"previously complete account stopped on {day}: {book.failure}")
        item = book.stocks.tax.days[-1]
        paid, tax, self.waiting = _payments(item, self.waiting, book.stocks._pending.keys())
        current = {
            s: (n, n*book.prices[s]) for s, n in book.holdings.items()
            if s not in ledger.funds.INDUSTRIES
        }
        touched = self.prior.keys() | current.keys()
        flows = {}
        change = ZERO
        for _, d, s, n, _, px, fee, net, *_ in book.fills[first:]:
            change += net
            if s in ledger.funds.INDUSTRIES:
                continue
            q = ledger.orders.quote(False, s, d, "buy" if n > 0 else "sell", px, abs(n))
            if (
                d != day or s in flows or not n or q.total_cost != fee or q.cash_change != net
            ):
                raise ValueError("inconsistent stock execution or friction")
            flows[s] = (q.amount if n > 0 else ZERO, q.amount if n < 0 else ZERO, fee)
        fund_paid = D(book.funds.summary()["cash_paid"])
        if (
            item.trade_date != day or book.stocks.receivable
            or not (flows.keys() | paid.keys() | tax.keys()) <= touched
            or sum((v for _, v in current.values()), ZERO) != book.stock_mv
            or book.cash-cash != change+sum(paid.values(), ZERO)-item.tax+fund_paid-self.fund_paid
        ):
            raise ValueError("unexplained closing cash, inventory or tax")
        self.fund_paid = fund_paid
        for s in sorted(touched):
            before, opening = self.prior.get(s, (0, ZERO))
            after, closing = current.get(s, (0, ZERO))
            self.points.append(Point(
                day, s, market.industry(s), before, after, opening, closing,
                *flows.get(s, (ZERO, ZERO, ZERO)), paid.get(s, ZERO), tax.get(s, ZERO),
                book.equity[-1],
            ))
        self.prior = current

    def report(self, days):
        result = self.book.outcome(days)
        if self.waiting or digest(result) != self.expected:
            raise ValueError("full account trace differs from archive")
        total = _amounts(self.points)
        if (
            total["pnl"] != result["stock_pnl"] or total["dividends"] != result["stock_gross"]
            or total["tax"] != result["tax"]
            or total["sales"]-total["buys"]-total["friction"] != self.book.stock_cash
            or total["value_change"] != self.book.stock_mv
        ):
            raise ValueError("stock attribution differs from the full account")
        return dict(
            name=result["name"], interval=result["interval"], supplemental=result["supplemental"],
            account_sha256=self.expected, stock_daily_sha256=digest(self.points),
            stock_pnl=total["pnl"], full=total,
            h1=_half(self.points, days, self.book.equity),
        )


def _amounts(points):
    row = {
        key: sum((getattr(p, key) for p in points), ZERO)
        for key in ("buys", "sales", "friction", "dividends", "tax", "pnl")
    }
    row["value_change"] = sum((p.closing-p.opening for p in points), ZERO)
    return row


def _group(points, key):
    rows = defaultdict(list)
    for p in points:
        rows[getattr(p, key)].append(p)
    return dict(sorted(rows.items()))


def _stats(points, sessions):
    equity_days = peak = ZERO
    peak_day, members = None, {}
    days_held = max_held = max_labels = 0
    for day, batch in _group(points, "day").items():
        live = {p.symbol: p.industry for p in batch if p.shares}
        if not live:
            continue
        value = sum((p.closing for p in batch), ZERO)
        fraction = value / batch[0].equity
        if fraction > peak:
            peak, peak_day, members = fraction, day, live
        days_held += 1
        max_held = max(max_held, len(live))
        max_labels = max(max_labels, len(set(live.values())))
        equity_days += fraction
    return dict(
        **_amounts(points), days_held=days_held, exposure=equity_days/sessions,
        peak_exposure=peak, peak_date=peak_day, peak_members=members,
        max_held=max_held, max_labels=max_labels,
    )


def _half(points, days, equity):
    a, b = days.index(START), days.index(END)
    sessions = b-a
    subset = [p for p in points if START < p.day <= END]
    total = _amounts(subset)
    symbols, industries = {}, {}
    for s, block in _group(subset, "symbol").items():
        first, last = block[0], block[-1]
        symbols[s] = dict(
            **_stats(block, sessions), opening=first.opening, closing=last.closing,
            opening_shares=first.prior, closing_shares=last.shares,
            labels=sorted({p.industry for p in block}),
        )
        if last.closing-first.opening != symbols[s]["value_change"]:
            raise ValueError("unreconciled symbol boundary")
    # Apply each close's industry to that day's change, even on a full exit. A label
    # change cannot create a gain or loss on the previous close's entire position.
    for label, block in _group(subset, "industry").items():
        industries[label] = dict(
            **_stats(block, sessions), symbols=sorted({p.symbol for p in block}),
        )
    if any(
        sum((row[key] for row in grouped.values()), ZERO) != value
        for grouped in (symbols, industries) for key, value in total.items()
    ):
        raise ValueError("symbol or industry attribution drift")
    return dict(
        sessions=sessions, start_equity=equity[a], end_equity=equity[b],
        stock_pnl=total["pnl"], stock_contribution=total["pnl"]/equity[a],
        total=total, by_symbol=symbols, by_industry=industries,
        watch=_stats([p for p in subset if p.symbol in WATCH], sessions),
    )


def _references(h, rows, days):
    study.verify_plan()
    keys = set(product(ranks.NAMES, (20, 60), (False, True)))
    if (
        len(rows) != len(keys) or len(days) != study.BLOCK or digest(days) != CALENDAR
        or digest(h.proof) != INPUT_SHA
        or any(
            type(row["offset"]) is not int or row["offset"] or row["stress"] is not False
            or type(row["supplemental"]) is not bool or "trace" not in row for row in rows
        )
    ):
        raise ValueError("expected the 44 complete archived recent accounts and market")
    indexed = {(r["name"], r["interval"], r["supplemental"]): r for r in rows}
    if indexed.keys() != keys:
        raise ValueError("missing or duplicate recent account")
    ordered = [indexed[key] for key in sorted(indexed)]
    if digest(ordered) != ROWS_SHA:
        raise ValueError("reference account evidence changed")
    return ordered


def _labels(market, history):
    for symbol in WATCH:
        if not market.listed(symbol):
            raise ValueError("unverified diagnostic stock identity")
        label = market.industry(symbol)
        records = history[symbol]
        if not records or records[-1]["industry"] != label:
            records.append(dict(industry=label, start=market.day, sessions=0))
        records[-1]["end"] = market.day
        records[-1]["sessions"] += 1


def analyze(h, rows) -> dict:
    """Accept verified History and decoded offset-zero base accounts. No raw or archive I/O."""
    days = h.days[-study.BLOCK:]
    references = _references(h, rows, days)
    h.verify_derived()
    observers = [Observer(r, h.funds) for r in references]
    watch = {s: [] for s in WATCH}

    def required():
        return set(WATCH).union(*(obs.book.required() for obs in observers))

    proof, i = [], 0
    for batch in venue.batches(h, required, start=days[0]):
        proof.append(batch.proof)
        for day in batch.days:
            if i == len(days) or days[i] != day:
                raise ValueError("non-contiguous recent sessions")
            market = batch.day(day)
            _labels(market, watch)
            candidates = ranks.queues(*h.tape[day], h.panel[day])
            for obs in observers:
                obs.step(market, candidates)
            i += 1
    if i != len(days):
        raise ValueError("incomplete recent window")
    h.verify()
    return dict(
        version=VERSION, research_only=True, ex_post=True, pit_verified=False,
        tradability_verified=False, survivorship_bias_resolved=False,
        source=ARCHIVE, source_sha256=ARCHIVE_SHA, rows_sha256=ROWS_SHA,
        market_sha256=INPUT_SHA, calendar_sha256=CALENDAR, batches_sha256=digest(proof),
        start=days[0], end=days[-1], h1_open=START, h1_close=END, offset=0, stress=False,
        watch_labels=watch, accounts=[obs.report(days) for obs in observers],
    )
