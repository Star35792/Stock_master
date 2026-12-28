"""Isolated research ledger for distribution ex dates during validated suspensions."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from types import SimpleNamespace

from app.backtest.stock_scenario import StockReplayScenario, UnsettledStockAction
from scripts.research import replay_dynamic_stock_pool as replay


@dataclass(frozen=True)
class Sources:
    states: dict
    actions: dict
    sha256: str


def sources(con, inputs, days):
    """Read only from the same control connection. Delisting never qualifies."""
    symbols = sorted({
        s for d, events in inputs.events.items() for s in events if (s, d) in inputs.suspended_days
    })
    states, actions = defaultdict(list), defaultdict(list)
    if not symbols:
        return Sources({}, {}, replay.digest([]))
    statuses = con.execute("""
        SELECT e.symbol,e.trade_date,e.status,e.source_name,e.batch_id,u.list_date,u.delist_date
        FROM control.market.security_status_event e
        JOIN security u ON u.symbol=e.symbol AND u.security_type='stock'
        WHERE e.symbol IN (SELECT unnest(?)) AND e.trade_date BETWEEN ? AND ?
        ORDER BY ALL
    """, [symbols, days[0], days[-1]]).fetchall()
    for s, d, *values in statuses:
        states[s, d].append(tuple(values))
    query = con.execute("""
        SELECT symbol,ex_date,action_type,cash_dividend,bonus_share_ratio,transfer_share_ratio,
               rights_issue_ratio,rights_issue_price,split_ratio,source_name,record_date,
               payment_date,source_event_id,id
        FROM actions WHERE symbol IN (SELECT unnest(?)) AND ex_date BETWEEN ? AND ?
        ORDER BY ALL
    """, [symbols, days[0], days[-1]])
    fields = [f[0] for f in query.description]
    records = query.fetchall()
    for row in records:
        actions[row[:2]].append(SimpleNamespace(**dict(zip(fields, row, strict=True))))
    return Sources(dict(states), dict(actions), replay.digest([statuses, records]))


def require(condition, message, key):
    if not condition:
        raise UnsettledStockAction(f"{message} for {key[0]} on {key[1]}")


def terms(facts, key):
    rows = facts.actions.get(key, [])
    require(len(rows) == 1, "ambiguous suspended distribution", key)
    action = rows[0]
    cash, bonus, transfer = (
        Decimal() if v is None else v
        for v in (action.cash_dividend, action.bonus_share_ratio, action.transfer_share_ratio)
    )
    require(
        (action.symbol, action.ex_date) == key and (action.source_name or "").strip()
        and action.id and action.id > 0
        and (not action.record_date or action.record_date < key[1])
        and not (action.rights_issue_ratio or action.rights_issue_price or action.split_ratio)
        and all(isinstance(x, Decimal) and x.is_finite() and x >= 0
                for x in (cash, bonus, transfer))
        and action.action_type in {"cash_dividend", "bonus_share", "mixed"}
        and (cash > 0) == (action.action_type in {"cash_dividend", "mixed"})
        and (bonus + transfer > 0) == (action.action_type in {"bonus_share", "mixed"}),
        "unverified suspended distribution", key,
    )
    return action, replay.stock_event(action)


def state(facts, inputs, key):
    rows = facts.states.get(key, [])
    require(len(rows) == 1, "ambiguous suspension state", key)
    status, source, batch, start, end = rows[0]
    require(
        (source or "").strip() and batch and batch > 0 and start and start <= key[1]
        and (not end or key[1] < end) and key not in inputs.marks,
        "invalid suspension provenance or listing", key,
    )
    if status == "suspended":
        require(
            key in inputs.suspended_days and key not in inputs.quotes
            and key[1] not in inputs.calendar[key[0]], "conflicting suspension and bar", key,
        )
        return status
    bar = inputs.quotes.get(key)
    require(
        status == "normal" and inputs.audit.status.get(key) == status
        and key not in inputs.suspended_days and key[1] in inputs.calendar[key[0]]
        and bar and (bar.symbol, bar.trade_date) == key and bar.adjust_type == "none"
        and bar.quality_status == "trusted" and not bar.is_suspect and bar.is_suspended is False
        and (bar.source_name or "").strip() and bar.open and bar.open > 0,
        "missing verified trading session", key,
    )
    return status


@dataclass(frozen=True, kw_only=True)
class Ledger(StockReplayScenario):
    """Keep the old marked lot intact until the first observed trading session."""

    inputs: object
    facts: Sources
    days: list[date]
    defer: bool
    pending: dict = field(default_factory=dict)
    completed: list = field(default_factory=list)
    openings: list = field(default_factory=list)
    paid: dict = field(default_factory=dict)
    applied: dict = field(default_factory=dict)

    def start(self, symbol, day, held):
        key = symbol, day
        action, event = terms(self.facts, key)
        require(state(self.facts, self.inputs, key) == "suspended", "not suspended", key)
        i = self.days.index(day)
        j = i - 1
        while j >= 0:
            previous = symbol, self.days[j]
            if state(self.facts, self.inputs, previous) == "normal":
                break
            require(previous not in self.facts.actions, "earlier suspension action", previous)
            j -= 1
        require(j >= 0, "no prior mark", key)
        require(
            (not action.record_date or action.record_date in self.days[j:i])
            and (not action.payment_date or action.payment_date >= (action.record_date or day)),
            "unverified entitlement or payment chronology", key,
        )
        close = self.inputs.quotes[symbol, self.days[j]].close
        require(close and close > 0, "invalid frozen mark", key)
        self.pending[symbol] = dict(
            symbol=symbol, ex_date=day, last_quote=self.days[j], held=held, prior_close=close,
            frozen_value=held*close, source_id=action.id, source_name=action.source_name,
            record_date=action.record_date, payment_date=action.payment_date, terms=event,
        )

    def advance(self, symbol, day, quantities):
        key = symbol, day
        item = self.pending[symbol]
        require(quantities.get(symbol) == item["held"], "changed suspended holding", key)
        require(
            key not in self.facts.actions and symbol not in self.events[day],
            "overlapping distribution", key,
        )
        if state(self.facts, self.inputs, key) == "suspended":
            return Decimal()
        require(
            not item["payment_date"] or item["payment_date"] <= day,
            "later payment date", key,
        )
        # The first real opening is observable now. Never shift any reference band.
        event = item["terms"]
        due = self.apply(day, {symbol: event}, quantities, {symbol})
        held = item["held"]
        gross = (held*event.cash_per_share).quantize(Decimal("0.01"), ROUND_HALF_UP)
        tax = (gross*self.tax_rate).quantize(Decimal("0.01"), ROUND_HALF_UP)
        extra = held*event.extra_shares
        added = int(extra) + (int(extra) != extra and self.stress.fractional == "ceil")
        if due != gross - tax or quantities[symbol] != held + added:
            raise ValueError("suspended entitlement accounting mismatch")
        item.update(
            released=day, added=added, gross=gross, tax=tax, cash_due=due,
            suspended_sessions=self.days.index(day)-self.days.index(item["last_quote"])-1,
            deferred_sessions=self.days.index(day)-self.days.index(item["ex_date"]),
        )
        self.completed.append(self.pending.pop(symbol))
        return due

    def apply(self, day, events, quantities, quoted):
        if not events:
            return Decimal()
        self.applied.setdefault(day, {}).update(events)
        return StockReplayScenario(
            {day: events}, self.industries, self.tax_rate, True, self.stress,
        ).apply_at_open(day, quantities, quoted)

    def apply_at_open(self, day, quantities, quoted):
        if day != self.days[len(self.openings)]:
            raise ValueError("replay skipped an exchange session")
        self.openings.append(replay.digest(sorted((s, q) for s, q in quantities.items() if q)))
        events = dict(self.events[day])
        due = Decimal()
        if self.defer:
            for s in list(self.pending):
                due += self.advance(s, day, quantities)
            for s in list(events):
                held = quantities.get(s, 0)
                if held and (s, day) in self.inputs.suspended_days:
                    self.start(s, day, held)
                    del events[s]
        due += self.apply(day, events, quantities, quoted)
        self.paid[day] = due
        return due

    def verify(self, result, *, dividend_tax=None):
        # Optional FIFO debits are separate from gross cash posted on ex-dates.
        taxes = {} if dividend_tax is None else dividend_tax
        if taxes:
            sales = {t.trade_date for t in result.trades if t.side == "sell"}
            if self.tax_rate or not taxes.keys() <= sales.intersection(self.days) or any(
                not isinstance(v, Decimal) or not v.is_finite() or v <= 0
                or v % Decimal("0.01") for v in taxes.values()
            ):
                raise ValueError("invalid or duplicate dividend withholding")
        if self.pending:
            s = sorted(self.pending)[0]
            require(False, "unsettled at end", (s, self.pending[s]["ex_date"]))
        if (
            len(self.openings) != len(self.days)
            or [p.trade_date for p in result.equity_curve] != self.days
        ):
            raise ValueError("incomplete settlement ledger")
        trades = defaultdict(list)
        for trade in result.trades:
            key = trade.symbol, trade.trade_date
            if (
                trade.trade_date <= trade.signal_date or key in self.inputs.marks
                or key in self.inputs.suspended_days
            ):
                raise ValueError("execution on unavailable day")
            trades[trade.trade_date].append(trade)
        cash = result.initial_cash
        for point in result.equity_curve:
            for trade in trades[point.trade_date]:
                value = trade.quantity * trade.fill_price
                cash += (value if trade.side == "sell" else -value) - trade.commission
                if cash != trade.cash_after or cash < 0:
                    raise ValueError("premature or unexplained buying power")
            cash += self.paid[point.trade_date] - taxes.get(point.trade_date, Decimal())
            if point.cash != cash or cash < 0:
                raise ValueError("dividend settlement mismatch")
        positions = {(p.symbol, p.trade_date): p for p in result.positions}
        for item in self.completed:
            s, resume = item["symbol"], item["released"]
            for d in self.days[self.days.index(item["last_quote"]):self.days.index(resume)]:
                p = positions.get((s, d))
                if (
                    not p or p.quantity != item["held"] or p.close != item["prior_close"]
                    or p.market_value != item["frozen_value"]
                ):
                    raise ValueError("incorrect suspended mark or position")
            # Without a verified resumption price band, do not certify any such fill.
            require(
                not any(t.symbol == s for t in trades[resume]),
                "unverified resumption fill", (s, resume),
            )
            p = positions.get((s, resume))
            if not p or p.quantity != item["held"] + item["added"]:
                raise ValueError("incorrect resumption position")
