"""Daily ETF entitlements in a shared research portfolio. No prices, orders or account NAV."""

from bisect import bisect_left
from collections import defaultdict
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, Inexact, localcontext

from app.backtest.cash_actions import CENT, ZERO, ShareAction, resolve

VERSION = "mixed_industry_etf_actions_v1"
EMPTY = frozenset()


def _units(holdings, symbol):
    n = holdings.get(symbol, 0)
    if type(n) is not int or n < 0:
        raise ValueError("invalid fund holding")
    return n


def _session(days, day):
    if type(day) is not date:
        raise ValueError("invalid fund session")
    i = bisect_left(days, day)
    if i == len(days) or days[i] != day:
        raise ValueError("fund session outside market")
    return i


def _action(m, e):
    """Validate the reviewed Shanghai ETF contract. Never inspect a quote's values."""
    symbol = e.symbol
    start = _session(m.days, e.record_date)
    end = _session(m.days, e.ex_date)
    if (
        symbol not in m.listings or not m.listings[symbol] <= e.record_date
        or type(e.announced_date) is not date or not e.announced_date <= e.record_date
        or start >= end
        or any(
            (symbol, d) not in m.bars or (symbol, d) in m.suspended
            for d in (e.record_date, e.ex_date)
        )
        or not all(isinstance(v, Decimal) and v.is_finite()
                   for v in (e.cash_per_share, e.split_ratio))
        or not all(isinstance(v, str) and v.strip() for v in (e.source_sha256, e.plan_sha256))
    ):
        raise ValueError("invalid ETF identity, session or distribution evidence")
    if e.kind == "cash_dividend":
        if (
            e.rounding != "exact" or e.cash_per_share <= 0 or e.split_ratio != 1
            or start + 1 != end or type(e.payment_date) is not date
            or e.payment_date < e.ex_date
        ):
            raise ValueError("unsupported ETF distribution")
        if e.payment_date <= m.days[-1]:
            _session(m.days, e.payment_date)
        return None
    if (
        (e.kind, e.rounding) not in (("split", "exact"), ("merge", "ceiling"))
        or e.payment_date is not None or e.cash_per_share
        or any((symbol, d) not in m.suspended for d in m.days[start+1:end])
    ):
        raise ValueError("unsupported ETF conversion or intervening trading session")
    return ShareAction(
        f"{symbol}:{e.ex_date}", symbol, "split" if e.kind == "split" else "consolidation",
        e.record_date, e.ex_date, e.announced_date, e.source_sha256, ratio=e.split_ratio,
        credit_date=e.ex_date, tradable_date=e.ex_date,
        fraction_rule="round_up" if e.kind == "merge" else "confirm",
    )


class Ledger:
    """One account per instance. Start with no ETF inventory on any session of Market.days.

    Call open before processing fills, close after them. Only close's return enters cash.
    The shared mapping need not contain flat symbols. Stocks are never modified or valued.
    """

    def __init__(self, m):
        self._days = m.days
        if (
            not self._days or any(type(d) is not date for d in self._days)
            or any(x >= y for x, y in zip(self._days, self._days[1:], strict=False))
        ):
            raise ValueError("invalid ETF calendar")
        self._symbols = frozenset(m.listings)
        if not self._symbols or any(
            len(s) != 9 or not s.startswith("5") or not s.endswith(".SH")
            or not s[:6].isascii() or not s[:6].isdecimal() for s in self._symbols
        ):
            raise ValueError("expected a Shanghai fund market")
        self._records = defaultdict(list)
        self._events = defaultdict(list)
        blocked = defaultdict(set)
        for s, d in m.suspended:
            _session(self._days, d)
            if s not in self._symbols or d < m.listings[s] or (s, d) in m.bars:
                raise ValueError("invalid or priced fund suspension")
            blocked[d].add(s)
        seen = set()
        for key, e in sorted(m.events.items()):
            identity = e.symbol, e.record_date
            if key != (e.symbol, e.ex_date) or identity in seen:
                raise ValueError("duplicate or miskeyed ETF entitlement")
            seen.add(identity)
            self._events[e.ex_date].append((e, _action(m, e)))
            self._records[e.record_date].append(key)
            blocked[e.ex_date].add(e.symbol)
        self._blocked = {d: frozenset(names) for d, names in blocked.items()}
        self._next = self._locked = None
        self._recorded, self._payments = {}, {}
        self._paid = self._due = ZERO
        self._counts = dict(cash_dividend=0, split=0, merge=0)
        self._examples = []

    @property
    def receivable(self) -> Decimal:
        """Accrued distributions only. Never add these to spending power."""
        return self._due

    def open(self, day: date, holdings: dict[str, int]) -> frozenset[str]:
        if self._locked is not None:
            raise ValueError("previous ETF session still open")
        i = self._next
        if i is None:
            i = _session(self._days, day)
            if any(_units(holdings, s) for s in self._symbols):
                raise ValueError("ETF window must start flat")
        if i == len(self._days) or self._days[i] != day:
            raise ValueError("skipped or repeated ETF session")
        for (symbol, _), expected in self._recorded.items():
            if _units(holdings, symbol) != expected:
                raise ValueError("ETF balance changed after registration")
        blocked = self._blocked.get(day, EMPTY)
        locked = {s: _units(holdings, s) for s in blocked} if blocked else EMPTY
        events = self._events.get(day)
        if not events:
            self._locked, self._next = locked, i
            return blocked
        updates, claims, reports = {}, [], []
        for e, action in events:
            # Earlier record dates belong to the flat period before this account began.
            n = self._recorded.get((e.symbol, day), 0)
            if locked[e.symbol] != n:
                raise ValueError("ETF ex-date quantity lacks a record")
            if not n:
                continue
            detail = dict(
                symbol=e.symbol, kind=e.kind, record=str(e.record_date), ex=str(day), eligible=n,
            )
            if action is None:
                with localcontext() as ctx:
                    ctx.traps[Inexact] = True
                    gross = n * e.cash_per_share
                amount = gross.quantize(CENT, ROUND_HALF_UP)
                claims.append((e.payment_date, amount))
                detail.update(amount=str(amount), payment_due=str(e.payment_date))
            else:
                change = resolve(action, n, day=day)
                updates[e.symbol] = locked[e.symbol] = change.quantity
                detail.update(
                    after=change.quantity, theoretical=str(change.theoretical),
                    ratio=str(e.split_ratio),
                )
            reports.append(detail)
        # Validate the whole batch before posting anything to the shared portfolio.
        for e, _ in events:
            self._recorded.pop((e.symbol, day), None)
        holdings.update(updates)
        for payment, amount in claims:
            self._payments.setdefault(payment, []).append(amount)
            self._due += amount
        for detail in reports:
            kind = detail["kind"]
            self._counts[kind] += 1
            if self._counts[kind] <= 2:
                self._examples.append(detail)
        self._locked, self._next = locked, i
        return blocked

    def close(self, day: date, holdings: dict[str, int]) -> Decimal:
        if self._locked is None or self._days[self._next] != day:
            raise ValueError("ETF close without corresponding open")
        if self._locked and any(
            _units(holdings, s) != expected for s, expected in self._locked.items()
        ):
            raise ValueError("ETF holding changed during a blocked session")
        if day in self._records:
            self._recorded.update({
                key: _units(holdings, key[0]) for key in self._records[day]
            })
        paid = ZERO
        if day in self._payments:
            paid = sum(self._payments.pop(day), ZERO)
            self._due -= paid
            self._paid += paid
        self._next += 1
        self._locked = None
        return paid

    def summary(self) -> dict:
        return dict(
            version=VERSION, cash_paid=format(self._paid, ".2f"),
            receivable=format(self._due, ".2f"), cash_events=self._counts["cash_dividend"],
            splits=self._counts["split"], merges=self._counts["merge"],
            unpaid=sum(map(len, self._payments.values())),
            recorded=sum(n > 0 for n in self._recorded.values()),
            examples=[dict(item) for item in self._examples],
        )
