"""One research-only cash book. Entry selection and invalidation are separate decisions."""

from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal as D

from scripts.research import (
    mixed_cash_account as ledger,
    mixed_cash_orders as orders,
    pure_stock_signals as pure,
    short_signal_panel as panel,
    short_term_statistics as stats,
)

FEES = ("F", "base", "stress")
INTERVAL = 5
RETRIES = 2
REPORT = (
    "name", "offset", "supplemental", "blocked", "completed_closes", "final", "total", "cagr",
    "drawdown", "sharpe", "turnover", "exposure", "flat_days", "friction", "fees", "stock_gross",
    "tax", "pending_tax", "grants", "declined", "deferred", "equity_sha256", "orders_sha256",
    "fills_sha256", "stock_actions", "trades", "trace", "peak_date", "trough_date", "worst_day",
)


@dataclass(slots=True)
class Lot:
    bought: date
    start: int
    deadline: date
    due: int
    trend: int = 0
    invalid: int = 0
    intent: str = ""
    late: bool = False

    @classmethod
    def from_open(cls, calendar, index):
        bought = calendar[index]
        end = stats.month_after(bought)
        # If a month reaches beyond the experiment, liquidation takes priority.
        last = bisect_right(calendar, end)-1
        return cls(bought, index, end, last-RETRIES if end <= calendar[-1] else len(calendar))

    def check(self, i, count, trend, valid):
        if self.intent:
            return
        self.trend = self.trend+1 if trend is not None and trend <= 0 else 0
        self.invalid = self.invalid+1 if valid is False else 0
        if i+1 >= self.due:
            self.intent = "month"
        elif i+1 >= count-1-RETRIES:
            self.intent = "end"
        elif self.trend >= 2:
            self.intent = "trend"
        elif self.invalid >= 2:
            self.intent = "invalid"


class Account(ledger.Book):
    tariffs = orders.HUAXIN

    def __init__(self, setup, market, calendar, *, trace=False):
        super().__init__(setup, market, trace=trace)
        self.calendar = calendar
        self.lots = {}
        self.reasons, self.sources = Counter(), Counter()
        self.events = [] if trace else None
        self.overdue = []
        self.holds = []
        self.legs = {}

    def _age(self, s, day):
        lot = self.lots[s]
        if day > lot.deadline and not lot.late:
            lot.late = True
            self.overdue.append((s, lot.bought, lot.deadline, day, lot.intent))
        self.audit["max_days"] = max(self.audit["max_days"], (day-lot.bought).days)

    def _after_open(self, market, blocked, retry, buys, sells, first):
        d, i = market.day, len(self.days)
        if self.calendar[i] != d or buys.keys() & sells.keys():
            raise ValueError("unexpected open or round trip")
        for s in self.lots:
            self._age(s, d)
        for _, _, s, n, _, _, _, change, _, source, _ in self.fills[first:]:
            self.sources[source] += 1
            if n > 0:
                if s in self.lots or s not in buys:
                    raise ValueError("top-up cannot restart a holding period")
                self.lots[s] = Lot.from_open(self.calendar, i)
                self.legs[s] = change
                self.audit["bought"] += 1
            else:
                lot = self.lots.pop(s)
                if s not in sells or s in self.holdings or not lot.intent or d <= lot.bought:
                    raise ValueError("exit without a prior signal or partial sale")
                self.holds.append((d-lot.bought).days)
                self.audit["held_sessions"] += i-lot.start
                self.reasons[lot.intent] += 1
                self.audit["late_sales"] += lot.late
                # Per-trade cash excludes dividends and their withholding. NAV includes both.
                self.audit["positive_legs"] += change + self.legs.pop(s) > 0
                if self.events is not None:
                    self.events.append(("sold", d, s, lot.intent, lot.bought, lot.deadline))
        if self.lots.keys() != self.holdings.keys():
            raise ValueError("position lacks a purchase date")
        self.audit["rejected_buys"] += sum(o.quantity > 0 for o in self.pending)-len(buys)
        self.audit["rejected_sales"] += sum(o.quantity < 0 for o in self.pending)-len(sells)

    def decision(self, market, candidates, equity):
        i = len(self.days)-1
        cfg, close = self.setup, candidates
        if close.day != market.day:
            raise ValueError("stale or forward signal")
        if self.cash != ledger.INITIAL+self.stock_cash+self.stocks._paid-self.stocks._tax:
            raise ValueError("daily stock cash mismatch")
        sensitivity = cfg.name.startswith("X")
        live = set()
        for s, lot in self.lots.items():
            if not lot.intent:
                value = close.evidence.get(s)
                valid = value.passes(cfg.name[1:]) if sensitivity and value else None
                trend = close.trend.get(s)
                self.audit["missing_trend"] += trend is None
                self.audit["missing_signal"] += sensitivity and valid is None
                lot.check(i, len(self.calendar), trend, valid)
                if lot.intent and self.events is not None:
                    self.events.append((
                        "exit", market.day, s, lot.intent, lot.bought, lot.deadline, trend, value,
                    ))
            if lot.intent:
                live.add(s)
        elapsed = i-cfg.offset
        new = {}
        if elapsed >= 0 and elapsed % cfg.interval == 0:
            self.audit["decisions"] += 1
            if i < len(self.calendar)-INTERVAL:
                queue = close.candidates(cfg.name)
                self.audit["empty_list"] += not queue
                new = pure._entries(self, market, equity, queue)
                if self.events is not None:
                    self.events.append((
                        "screen", market.day, [p.symbol for p in queue],
                        {s: close.evidence[s] for s in new},
                    ))
        if not live and not new:
            return None
        return {
            s: orders.Target(n, orders.SEAT) for s, n in self.holdings.items() if s not in live
        } | new

    def _schedule(self, market, decision, equity, blocked, retry, cash):
        # Re-freeze every live sale at the current close, including after a halt or share grant.
        if decision is None or len(self.days) == len(self.calendar):
            return
        self.pending = orders.freeze(
            market, decision, self.holdings, self.prices, equity, cash, self.setup.stress,
            self.audit, tariffs=self.tariffs,
        )
        if self.events is not None:
            self.events.extend(("order", order) for order in self.pending)

    def record(self, fee):
        result = self.outcome(self.calendar)
        if not result.get("blocked"):
            if self.pending or self.holdings:
                result["blocked"] = "unliquidated at end of window"
            elif self.overdue:
                result["blocked"] = "natural month exceeded"
            elif (
                self.audit["bought"] != len(self.holds) or result["pending_tax"]
                or result["trades"] != 2*len(self.holds) or self.fund_cash
                or self.cash != result["final"]
                or sum(self.invested, D()) < 0
                or len(self.log) != (result["trades"] + self.audit["rejected_buys"]
                                     + self.audit["rejected_sales"])
            ):
                raise ValueError("incomplete cash, tax, holding or order history")
        row = {key: result[key] for key in REPORT if key in result}
        if self.events is not None:
            trace = row.setdefault("trace", {})
            trace.update(events=self.events, orders=self.log)
            if "daily" not in trace:
                trace.update(daily=self.detail, fills=self.fills)
        row.update(
            fee=fee, audit=self.audit, exits=self.reasons, sources=self.sources,
            overdue=self.overdue, days_held=sum(self.holds), completed_closes=len(self.days),
        )
        if row.get("blocked"):
            row.update(
                failed_on=self.calendar[min(len(self.days), len(self.calendar)-1)],
                open_positions={s: (lot.bought, lot.deadline, lot.intent)
                                for s, lot in self.lots.items()},
                pending=self.pending, fills_sha256=panel.digest(self.fills),
                orders_sha256=panel.digest(self.log), equity_sha256=panel.digest(self.equity),
            )
        return row


class NoImpact(Account):
    tariffs = tuple(replace(model, impact_bps=D()) for model in orders.HUAXIN)
