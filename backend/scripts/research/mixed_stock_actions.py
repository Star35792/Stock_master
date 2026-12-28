"""Stock-only side of a shared cash account. ETF actions and valuation belong to the caller."""

import json
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal as D
from functools import lru_cache
from hashlib import sha256
from weakref import ref

from app.backtest.cash_dividend_tax import CashDividendTaxLedger
from app.backtest.cash_fees import money
from app.backtest.stock_scenario import ExDateEvent, StockExecutionStress, UnsettledStockAction
from app.market.cash_trading import _ETF
from scripts.ingest import collect_603883_distribution as issuer
from scripts.research import (
    main_board_eligibility as scope,
    main_board_tax_account as legacy,
    replay_dynamic_stock_pool as replay,
    stock_suspension_ledger as suspension,
)

VERSION = "mixed_stock_actions_v1"
EMPTY = frozenset()
ZERO = D()
SYMBOL, EX_DATE, OVERLAP = issuer.SYMBOL, issuer.EX_DATE, issuer.OVERLAP


@dataclass(frozen=True, kw_only=True)
class _Confirmed(replay.ReplayInputs):
    distribution: issuer.Distribution


def _terms(proof):
    return ExDateEvent(
        proof.cash_per_share, proof.transfer_ratio, "mixed", share_components_checked=True,
    )


def _overlay(inputs, proof):
    """A copy for actual settlement only. Never change the panel or prior execution data."""
    issuer.validate(proof)
    dates = inputs.calendar[SYMBOL]
    if (
        proof.disclosed >= proof.record_date or proof.ex_date != EX_DATE
        or proof.payment_date != EX_DATE or proof.listed_date != EX_DATE
        or EX_DATE not in dates or not dates.index(EX_DATE)
        or dates[dates.index(EX_DATE)-1] != proof.record_date
        or not all(_quoted(inputs, (SYMBOL, d)) for d in (proof.record_date, EX_DATE))
    ):
        raise ValueError("uncertain 603883 record, quote or settlement chronology")
    events = inputs.events.copy()
    events[EX_DATE] = dict(events[EX_DATE])
    events[EX_DATE][SYMBOL] = _terms(proof)
    return _Confirmed(
        inputs.quotes, inputs.calendar, inputs.marks, events, inputs.industries, inputs.audit,
        inputs.suspended_days, distribution=proof,
    )


def _controls(con, inputs, days, names):
    """Run the unchanged legacy check on one disjoint rectangle of symbol/session keys."""
    subset = replace(
        inputs, calendar={s: inputs.calendar[s] for s in names},
        events={d: {s: e for s, e in inputs.events.get(d, {}).items() if s in names}
                for d in days},
    )
    return legacy.verify_missing_dates(con, days, subset)


def prepare(con, inputs, days, proof=None):
    """Check execution days only. A reviewed overlap remains unsupported absent issuer proof."""
    days = list(days)
    if not days or days != sorted(set(days)) or any(type(d) is not date for d in days):
        raise ValueError("invalid execution calendar")
    if EX_DATE not in days or SYMBOL not in inputs.calendar:
        control = legacy.verify_missing_dates(con, days, inputs)
        return inputs, dict(**control, overlap=None)
    rows = tuple(con.execute("""
        SELECT id,symbol,ex_date,action_type,cash_dividend,bonus_share_ratio,
               transfer_share_ratio,rights_issue_ratio,rights_issue_price,split_ratio,
               source_name,record_date,payment_date,source_event_id
        FROM actions WHERE symbol=? AND ex_date=? ORDER BY id
    """, [SYMBOL, EX_DATE]).fetchall())
    event = inputs.events.get(EX_DATE, {}).get(SYMBOL)
    if rows != OVERLAP or event != ExDateEvent(ZERO, ZERO, "unsupported"):
        raise ValueError("unrecognized stock overlap or changed replay placeholder")
    checks = []
    others = inputs.calendar.keys()-{SYMBOL}
    if others:
        checks.append(_controls(con, inputs, days, others))
    idx = days.index(EX_DATE)
    for part in (days[:idx], days[idx+1:]):
        if part:
            checks.append(_controls(con, inputs, part, {SYMBOL}))
    overlap = dict(symbol=SYMBOL, ex_date=str(EX_DATE), ids=[r[0] for r in rows],
                   source_sha256=replay.digest(rows), resolved=False)
    if proof is not None:
        inputs = _overlay(inputs, proof)
        overlap.update(
            resolved=True, market_sha256=proof.sha256, evidence_sha256=proof.receipt.sha256,
            disclosed=str(proof.disclosed), record_date=str(proof.record_date),
            payment_date=str(proof.payment_date), listed_date=str(proof.listed_date),
            cash_per_share=str(proof.cash_per_share), transfer_ratio=str(proof.transfer_ratio),
        )
    return inputs, dict(
        observations=len(rows)+sum(r["observations"] for r in checks),
        sha256=replay.digest((days, checks, overlap)), overlap=overlap,
    )


@lru_cache(maxsize=2)
def _halts(calendar):
    """Index immutable exchange suspension keys once per batch, shared across accounts."""
    days = defaultdict(set)
    for symbol, d in calendar:
        if scope.ordinary(symbol):
            days[d].add(symbol)
    return {d: frozenset(v) for d, v in days.items()}


@lru_cache(maxsize=4096)
def _blocked(halts, events):
    """Events are an immutable tuple of today's symbols, independent of their amounts."""
    return halts.union(s for s in events if scope.ordinary(s))


@lru_cache(maxsize=8192)
def _stock(symbol):
    if scope.ordinary(symbol):
        return True
    if not _ETF.fullmatch(symbol):
        raise ValueError("unsupported security in shared account")
    return False


def _stocks(holdings):
    stocks = {}
    for s, q in holdings.items():
        if type(q) is not int or q <= 0 or not isinstance(s, str):
            raise ValueError("expected nonzero whole shares")
        if _stock(s):
            stocks[s] = q
    return stocks


def _quoted(inputs, key):
    b = inputs.quotes.get(key)
    return (
        key not in inputs.suspended_days and key not in inputs.marks
        and b is not None and (b.symbol, b.trade_date) == key
        and b.security_type == "stock" and b.adjust_type == "none"
        and b.is_suspended is False and b.quality_status == "trusted" and not b.is_suspect
        and isinstance(b.open, D) and b.open.is_finite() and b.open > 0
    )


class Ledger:
    """Run open before fills and close afterwards. Only the close return changes cash.

    The caller checks the main-board catalog, quote marks and missing record/payment dates
    against market controls for each batch. Never route ETF activity through this tax ledger.
    """

    def __init__(self, *, supplemental=False):
        if type(supplemental) is not bool:
            raise ValueError("supplemental must be boolean")
        self.supplemental = supplemental
        self.tax = CashDividendTaxLedger(retain_days=False)
        self._days = []
        self._sessions = 0
        self._marks = None
        self._positions, self._pending = {}, {}
        self._origin = self._open = None
        self._paid = self._tax = self._earned = ZERO
        self._counts, self._actions = Counter(), []
        self._journal = sha256(b"[")

    @property
    def receivable(self):
        # The frozen prior close still includes the distribution. Adding a claim to NAV
        # would double-count it. Only the resumption close releases the cash.
        return ZERO

    def _apply(self, day, positions, events, inputs, facts):
        """Stage in private copies, including any change to a still suspended entitlement."""
        pending = {s: v.copy() for s, v in self._pending.items()}
        stress = StockExecutionStress(
            fractional="floor" if self.supplemental else "block",
            decline_rights=self.supplemental,
        )
        needs_history = pending or (
            self.supplemental and any((s, day) in inputs.suspended_days for s in events)
        )
        ledger = suspension.Ledger(
            {day: events}, {}, ZERO, True, stress, inputs=inputs, facts=facts,
            days=[*self._days, day] if needs_history else [],
            defer=self.supplemental, pending=pending,
        )
        due = ZERO
        for s in tuple(pending):
            due += ledger.advance(s, day, positions)
        dividends, records, ordinary, audit = {}, {}, {}, []
        for s, event in sorted(events.items()):
            key = s, day
            if key == (SYMBOL, EX_DATE):
                if not isinstance(inputs, _Confirmed):
                    raise UnsettledStockAction(f"unverified 603883 distribution {key}")
                proof = inputs.distribution
                if (
                    event != _terms(proof) or not self._days
                    or self._days[-1] != proof.record_date
                ):
                    raise UnsettledStockAction(f"unverified 603883 record balance {key}")
                records[s] = proof.record_date
            if self.supplemental and key in inputs.suspended_days:
                ledger.start(s, day, positions[s])
                item = pending[s]
                if event != item["terms"] and (
                    event.kind != "unsupported" or event.cash_per_share or event.extra_shares
                    or event.rights_terms is not None
                ):
                    raise UnsettledStockAction(f"conflicting suspended action {key}")
                event = item["terms"]
                if event.cash_per_share and item["record_date"] is not None:
                    if not self._days or item["record_date"] != self._days[-1]:
                        raise UnsettledStockAction(f"nonadjacent stock record date {key}")
                    records[s] = item["record_date"]
            else:
                ordinary[s] = event
            if event.cash_per_share:
                dividends[s] = event.cash_per_share
            audit.append(dict(
                day=day, symbol=s, kind=event.kind, held=positions[s], deferred=s in pending,
                cash_per_share=event.cash_per_share, extra_shares=event.extra_shares,
            ))
        due += ledger.apply(day, ordinary, positions, {
            s for s in ordinary if _quoted(inputs, (s, day))
        })
        credits = {}
        for s, event in ledger.applied.get(day, {}).items():
            old = self._positions[s]
            added = positions[s]-old
            if added != int(old*event.extra_shares) or added < 0:
                raise ValueError("unexplained stock credit")
            if added:
                credits[s] = added
        earned = sum((money(self._positions[s]*p) for s, p in dividends.items()), ZERO)
        outstanding = sum((
            money(item["held"]*item["terms"].cash_per_share) for item in pending.values()
        ), ZERO)
        if self._paid+due+outstanding != self._earned+earned:
            raise ValueError("deferred stock cash does not reconcile")
        for item in ledger.completed:
            audit.append(dict(
                day=day, symbol=item["symbol"], kind="released", ex_date=item["ex_date"],
                gross=item["gross"], added=item["added"], deferred_days=item["deferred_sessions"],
                prior_close=item["prior_close"], frozen_value=item["frozen_value"],
            ))
        self._actions.extend([*audit, *stress.adjustments])
        self._counts.update(a["kind"] for a in stress.adjustments)
        self._counts["deferred"] += len(ledger.completed)
        self._counts["grant_events"] += sum(
            bool(event.extra_shares) for event in ledger.applied.get(day, {}).values()
        )
        self._pending = pending
        self._origin = (ref(inputs), ref(facts)) if pending else None
        return dividends, records, credits, due, earned

    def open(self, day, holdings, inputs, facts):
        """Adjust stock quantities only. An unresolved action cannot generate a fill."""
        if (
            self._open is not None or type(day) is not date
            or self._days and day <= self._days[-1]
        ):
            raise ValueError("unpaired or unordered stock opening")
        if self._origin and (self._origin[0]() is not inputs or self._origin[1]() is not facts):
            raise UnsettledStockAction("unsettled at stock batch boundary")
        positions = _stocks(holdings)
        if positions != self._positions:
            raise ValueError("stock inventory changed since the last close")
        events = inputs.events.get(day)
        blocked = _halts(frozenset(inputs.suspended_days)).get(day, EMPTY)
        if inputs.marks:
            if self._marks is None or self._marks[0]() is not inputs:
                self._marks = ref(inputs), _halts(frozenset(inputs.marks))
            blocked = blocked.union(self._marks[1].get(day, EMPTY))
        held_events = {}
        if events:
            blocked = _blocked(blocked, tuple(events))
            held_events = {s: events[s] for s in positions if s in events}
        if self._pending:
            blocked = blocked.union(self._pending)
        if held_events or self._pending:
            details = self._apply(day, positions, held_events, inputs, facts)
            holdings.update(positions)
        else:
            details = None
        self._open = day, blocked, positions, details
        return blocked

    def close(self, day, holdings, buys, sells):
        """Report gross cash paid less the FIFO sale debit. The result can be negative."""
        if self._open is None or self._open[0] != day:
            raise ValueError("stock close without matching opening")
        _, blocked, before, details = self._open
        if not isinstance(buys, dict) or not isinstance(sells, dict) or buys.keys() & sells.keys():
            raise ValueError("expected one signed stock fill per symbol")
        expected = before.copy() if buys or sells else before
        for trades, sign in ((buys, 1), (sells, -1)):
            for s, q in trades.items():
                if (
                    not isinstance(s, str) or not scope.ordinary(s) or scope.pre_merger(s, day)
                    or type(q) is not int or q <= 0 or s in blocked
                ):
                    raise ValueError("invalid stock fill or frozen entitlement")
                after = before.get(s, 0)+sign*q
                if after < 0:
                    raise ValueError("uncovered stock sale")
                if after:
                    expected[s] = after
                else:
                    expected.pop(s)
        if expected != _stocks(holdings):
            raise ValueError("unexplained closing stock inventory")
        dividends, records, credits, due, earned = details or (None, None, None, ZERO, ZERO)
        if dividends or credits or buys or sells:
            item = self.tax.close(
                day, dividends=dividends, record_dates=records, credits=credits,
                buys=buys, sells=sells,
            )
            if self.tax.positions != expected:
                raise ValueError("tax lots differ from closing shares")
            self._note(item)
        else:
            item = self.tax.close(day)
        if earned != item.gross or (item.tax and not sells):
            raise ValueError("unreconciled cash entitlement or sale tax")
        self._positions = expected
        # Only retain the prior mark and current frozen span needed by Ledger.start/advance.
        if not self._pending and blocked.isdisjoint(expected):
            self._days.clear()
        self._days.append(day)
        self._sessions += 1
        self._paid += due
        self._earned += earned
        self._tax += item.tax
        self._open = None
        return due-item.tax

    def _note(self, item):
        # Stream exactly the same JSON array as main_board_tax_account.Withholding.notes.
        note = (
            item.trade_date, item.gross, item.tax,
            [(m.symbol, m.opening, m.buys, m.sells, m.credits,
              m.right.cash_per_share if m.right else None) for m in item.movements],
            [(x.symbol, x.lot.acquired, x.lot.quantity, x.basis, x.rate, x.tax)
             for x in item.lines if x.basis],
        )
        if self._counts["notes"]:
            self._journal.update(b", ")
        self._journal.update(json.dumps(note, default=str, sort_keys=True).encode())
        self._counts["notes"] += 1

    def summary(self):
        """Finalize only a completed close with no unreleased suspension claim."""
        if self._open is not None:
            raise ValueError("unclosed stock session")
        if self._pending:
            raise UnsettledStockAction("unsettled at end of stock window")
        report = self.tax.summary()
        if (
            report["days"] != self._sessions or report["gross"] != self._earned
            or self._earned != self._paid or report["tax"] != self._tax
            or self.tax.positions != self._positions
        ):
            raise ValueError("unreconciled closing stock ledger")
        journal = self._journal.copy()
        journal.update(b"]")
        return dict(
            version=VERSION, supplemental=self.supplemental,
            tax=dict(**report, journal_sha256=journal.hexdigest()),
            cash_paid=self._paid, tax_debited=self._tax, net_cash=self._paid-self._tax,
            receivable=self.receivable, grant_events=self._counts["grant_events"],
            declined_rights=self._counts["declined_rights"],
            estimated_shares=self._counts["estimated_shares"], deferred=self._counts["deferred"],
            actions_sha256=replay.digest(self._actions),
            examples=[row.copy() for row in self._actions[:3]],
        )
