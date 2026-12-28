"""Opt-in, evidence-bound non-subscription for three ordinary mainland A-share issues."""

from collections.abc import Mapping
from decimal import Decimal as D

from app.backtest.stock_scenario import ExDateEvent, UnsettledStockAction
from scripts.ingest import collect_main_board_rights as issuer
from scripts.research import mixed_stock_actions as stocks

VERSION = "mixed_strict_non_subscription_v1"


def _checked(proofs):
    if not isinstance(proofs, Mapping) or proofs.keys() != issuer.ACTIONS.keys():
        raise ValueError("expected all three reviewed rights issues")
    snapshots, batches, coverage = set(), set(), set()
    for key, proof in proofs.items():
        issuer.validate(proof)
        span = (proof.record_date, *proof.suspended_days, proof.ex_date)
        if (
            (proof.symbol, proof.ex_date) != key or proof.action != issuer.ACTIONS[key]
            or len(span) != 8 or tuple(sorted(set(span))) != span
            or proof.disclosed >= proof.record_date or coverage.intersection(span)
        ):
            raise ValueError("wrong rights action or overlapping observations")
        coverage.update(span)
        snapshots.update(r.snapshot_id for r in proof.receipts)
        batches.update(r.batch_id for r in proof.receipts)
    if len(snapshots) != issuer.COUNT or len(batches) != issuer.COUNT:
        raise ValueError("shared issuer evidence between rights issues")


def _observed(inputs, symbol, day, state):
    """The execution calendar omits suspended keys. Its dated history still includes them."""
    audit = inputs.audit
    if audit is None or symbol not in inputs.calendar:
        return False
    history = getattr(audit, "status_history", {}).get(symbol, ())
    if [status for d, status in history if d == day] != [state]:
        return False
    key = symbol, day
    if state == "suspended":
        return (
            key in inputs.suspended_days and day not in inputs.calendar[symbol]
            and key not in inputs.quotes and key not in inputs.marks
            and symbol not in inputs.events.get(day, {})
        )
    return (
        day in inputs.calendar[symbol] and audit.status.get(key) == "normal"
        and stocks._quoted(inputs, key)
        and bool((getattr(inputs.quotes[key], "source_name", None) or "").strip())
    )


def _resumed(proof, inputs, day):
    event = inputs.events.get(day, {}).get(proof.symbol)
    return (
        day == proof.ex_date and _observed(inputs, proof.symbol, day, "normal")
        and event == ExDateEvent(D(), D(), "unsupported", (proof.ratio, proof.price))
        and all(isinstance(v, D) and v.is_finite() for v in (
            event.cash_per_share, event.extra_shares, *event.rights_terms,
        ))
    )


class Ledger(stocks.Ledger):
    """Use as Book.stocks before the first open. The runner verifies sources on both ends."""

    def __init__(self, proofs):
        _checked(proofs)
        super().__init__(supplemental=False)
        self._records = {p.record_date: p for p in proofs.values()}
        self._ex = {p.ex_date: p for p in proofs.values()}
        self._waiting = self._check_close = None
        self._verified = []

    def open(self, day, holdings, inputs, facts):
        # A fresh cash window can start mid-halt. No prior holding means no entitlement.
        end = self._ex.get(day)
        if self._waiting is not None:
            proof, quantity, i = self._waiting
            s = proof.symbol
            if (
                day != (*proof.suspended_days, proof.ex_date)[i]
                or holdings.get(s) != quantity or self.tax.positions.get(s) != quantity
            ):
                raise UnsettledStockAction(f"changed rights calendar or inventory for {s} on {day}")
            if i < len(proof.suspended_days):
                if not _observed(inputs, s, day, "suspended"):
                    raise UnsettledStockAction(f"unverified rights suspension for {s} on {day}")
            elif end != proof or not _resumed(proof, inputs, day):
                raise UnsettledStockAction(f"unverified rights resumption for {s} on {day}")
        elif end and holdings.get(end.symbol):
            raise UnsettledStockAction(f"no rights record balance for {end.symbol} on {day}")
        blocked = super().open(day, holdings, inputs, facts)
        # Keep the original halt and event vetoes even when settlement has zero cash effect.
        if self._waiting and self._waiting[0].symbol not in blocked:
            raise ValueError("missing rights veto")
        target = self._records.get(day) or end
        self._check_close = (target, inputs) if target else None
        return blocked

    def _apply(self, day, positions, events, inputs, facts):
        if self._waiting is None or day != self._waiting[0].ex_date:
            return super()._apply(day, positions, events, inputs, facts)
        proof, held, _ = self._waiting
        s = proof.symbol
        # Only filter the private settlement subset. The original market event still vetoes
        # any fill. Let all other same-day events pass strict accounting before recording.
        if events.get(s) != inputs.events[day][s] or positions[s] != held:
            raise UnsettledStockAction(f"inconsistent rights entry for {s} on {day}")
        others = {symbol: event for symbol, event in events.items() if symbol != s}
        result = super()._apply(day, positions, others, inputs, facts)
        note = dict(
            kind="verified_non_subscription", symbol=s, held=held, day=day,
            record_date=proof.record_date, payment_start=proof.payment_start,
            payment_end=proof.payment_end, clearing_date=proof.clearing_date,
            ratio=proof.ratio, price=proof.price, added=0, cash_effect=D(),
            action_id=proof.action[0], market_sha256=proof.sha256,
        )
        self._verified.append(note)
        self._actions.append(note)
        self._counts["declined_rights"] += 1
        return result

    def close(self, day, holdings, buys, sells):
        register = None
        if self._check_close:
            proof, inputs = self._check_close
            s = proof.symbol
            if day == proof.ex_date and (s in buys or s in sells):
                raise ValueError("rights event does not permit a trade")
            if s in holdings:
                if (
                    not _observed(inputs, s, day, "normal")
                    or day == proof.record_date and s in inputs.events.get(day, {})
                ):
                    raise UnsettledStockAction(f"unverified rights close for {s} on {day}")
                price = inputs.quotes[s, day].close
                if not isinstance(price, D) or not price.is_finite() or price <= 0:
                    raise UnsettledStockAction(f"missing rights close for {s} on {day}")
                if day == proof.record_date:
                    register = proof, holdings[s], 0
        net = super().close(day, holdings, buys, sells)
        if self._waiting:
            proof, quantity, i = self._waiting
            self._waiting = None if day == proof.ex_date else (proof, quantity, i+1)
        else:
            self._waiting = register
        self._check_close = None
        return net

    def summary(self):
        summary = super().summary()
        if self._waiting:
            raise UnsettledStockAction("unresolved rights at end of window")
        if self._verified:
            summary.update(version=VERSION, verified_declines=[x.copy() for x in self._verified])
        return summary
