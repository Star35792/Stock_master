"""Reconcile eight blocked 0927 accounts. Only the isolated exchange claim is followed."""

import json
from dataclasses import dataclass
from datetime import date
from decimal import Decimal as D

import duckdb

from app.backtest import cash_actions as ledger
from scripts.ingest import collect_002013_exchange as evidence
from scripts.research.replay_main_board_windows import (
    attribution as a,
    carry,
    original,
    paired,
    replay,
    suspended,
)

VERSION = "main_board_002013_entitlement_v1"
OLD, NEW = evidence.OLD, evidence.NEW
RECORD, END, LISTED = evidence.RECORD, evidence.END, evidence.LISTED
LAST, PRICE, UNITS = date(2023, 2, 7), D("10.78"), 200
BLOCK = f"held outside main-board lifetime {(OLD, END)}"
SEGMENTS = ("earliest", "early", "original")
KEYS = tuple(
    (60, i, "half", cost)
    for i in (23, 24, 28, 29) for cost in ("defer_floor", "defer_stress")
)


@dataclass(frozen=True, slots=True)
class Mark:
    day: date
    source_day: date
    price: D
    suspended: bool


def _price(bar):
    kind, close, suspended_day, quality, suspect, source = bar
    if (
        kind != "stock" or not isinstance(close, D) or not close.is_finite() or close <= 0
        or suspended_day is not False or quality != "trusted" or suspect
        or not (source or "").strip()
    ):
        raise ValueError("untrusted unadjusted close")
    return close


def _marks(con, catalog, days):
    """The last old quote is only a carry. New marks advance one day at a time."""
    old = [d for d in days if LAST <= d <= RECORD]
    new = [d for d in days if RECORD <= d <= LISTED]
    if (
        days != sorted(set(days)) or old[:1] != [LAST] or len(new) != 24
        or not set(evidence.CHECK_DAYS) <= set(new) or new[1] != END
        or catalog.admits(OLD, END)
    ):
        raise ValueError("invalid exchange calendar or old listing")
    params = [OLD, LAST, RECORD, NEW, RECORD, LISTED]
    statuses = con.execute("""
        SELECT symbol,trade_date,status,source_name,batch_id
        FROM control.market.security_status_event
        WHERE (symbol=? AND trade_date BETWEEN ? AND ?) OR
              (symbol=? AND trade_date BETWEEN ? AND ?) ORDER BY ALL
    """, params).fetchall()
    bars = con.execute("""
        SELECT symbol,trade_date,security_type,close,is_suspended,quality_status,
               is_suspect,source_name
        FROM market.daily_bar WHERE adjust_type='none' AND (
            (symbol=? AND trade_date BETWEEN ? AND ?) OR
            (symbol=? AND trade_date BETWEEN ? AND ?)) ORDER BY ALL
    """, params).fetchall()
    states = {}
    for symbol, day, status, source, batch in statuses:
        if (
            not (source or "").strip() or not batch or batch <= 0
            or status not in ("normal", "suspended") or (symbol, day) in states
        ):
            raise ValueError("ambiguous or unknown exchange status")
        states[symbol, day] = status
    quotes = {(s, d): _price(bar) for s, d, *bar in bars}
    keys = {(s, d) for s, dates in ((OLD, old), (NEW, new)) for d in dates}
    if (
        len(quotes) != len(bars) or keys != states.keys()
        or quotes.keys() != {key for key in keys if states[key] == "normal"}
        or any(not catalog.admits(s, d) for s, d in keys)
        or [d for d in old if (OLD, d) in quotes] != [LAST] or quotes[OLD, LAST] != PRICE
    ):
        raise ValueError("missing, duplicate or inconsistent quote or status")
    marks = []
    last = None
    for day in new:
        halted = states[NEW, day] == "suspended"
        if not halted:
            last = day
        if last is None:
            raise ValueError("suspended without an earlier successor mark")
        marks.append(Mark(day, last, quotes[NEW, last], halted))
    return marks, replay.digest((old, new, statuses, bars))


def _entry(trades):
    """Walk back to the most recent flat balance. Corporate actions are checked separately."""
    shares = UNITS
    for fill in reversed(trades):
        if fill.symbol != OLD:
            continue
        if (
            fill.side not in ("buy", "sell") or type(fill.quantity) is not int
            or fill.quantity <= 0 or fill.trade_date > LAST
        ):
            raise ValueError("invalid old share fill")
        shares += fill.quantity if fill.side == "sell" else -fill.quantity
        if shares < 0:
            raise ValueError("unexplained old share quantity")
        if not shares:
            return fill.trade_date
    raise ValueError("missing old position origin")


def _accounts(con, days, states, past, anchor):
    # observed checks the full archived row, including adjustments and failed accounts.
    rows = a.observed("continuous", days, states, past, anchor)
    before = days[:days.index(END)]
    result = []
    for key in KEYS:
        clock, offset, name, mode = key
        book, row = states[key].book, rows[key]
        if (
            row.get("blocked") != BLOCK or row["trades_before_block"] != len(book.trades)
            or row["trades_sha256"] != replay.digest(book.trades)
            or [p.trade_date for p in book.daily] != before or before[-1] != RECORD
            or book.positions.get(OLD) != UNITS or book.positions.get(NEW, 0)
            or book.prices.get(OLD) != PRICE
        ):
            raise ValueError("different blocked account, trades or record balance")
        entry = _entry(book.trades)
        if entry not in before:
            raise ValueError("old entry outside the verified calendar")
        result.append(dict(
            interval=clock, offset=offset, name=name, mode=mode, entry=entry,
            blocked=END, days=len(before), trades=len(book.trades),
            trades_sha256=row["trades_sha256"], row_sha256=replay.digest(row),
            stale_orders=sum(
                int(s in orders) for s in (OLD, NEW)
                for orders in (book.pending, book.retry_sells, book.deferred_buys)
            ),
        ))
    # Check the complete holding span even if an acquisition preceded this market segment.
    # An event of any kind requires an independent assessment of quantity and tax lots.
    _require_clear(con, min(item["entry"] for item in result))
    return result


def _require_clear(con, first):
    if con.execute("""
        SELECT 1 FROM market.corporate_action WHERE
            (symbol=? AND (ex_date BETWEEN ? AND ? OR record_date BETWEEN ? AND ?)) OR
            (symbol=? AND (ex_date BETWEEN ? AND ? OR record_date BETWEEN ? AND ?))
        LIMIT 1
    """, [OLD, first, END, first, END, NEW, END, LISTED, END, LISTED]).fetchone():
        raise ValueError("unresolved distribution, tax or other stock action")


def _trace(action, marks, *, bound="strict", quantity=UNITS):
    """Report closes only. No publication timestamp or execution authority is inferred."""
    days = [m.day for m in marks]
    book = ledger.ActionLedger([action], days, bound=bound)
    units, path = {OLD: quantity}, []
    awarded = None
    for mark in marks:
        day = mark.day
        try:
            step = book.open(day, units, ended=(OLD,) if day == END else (), pending_tax=())
        except ledger.UnresolvedAction as exc:
            if (
                day != END or bound != "strict" or units != {OLD: quantity}
                or str(exc) != f"unconfirmed fractional allocation for {action.event_id}"
            ):
                raise
            return dict(blocked=day, reason=str(exc), unconverted=quantity)
        if book.close(day, units):
            raise ValueError("unexpected cash consideration")
        if day == RECORD:
            continue
        if day == END:
            item, = step.converted
            if (
                item.estimated != bound or bound == "strict" or item.eligible != quantity
                or item.symbol != NEW or not {OLD, NEW} <= step.invalidate
            ):
                raise ValueError("unverified exchange or stale instructions")
            awarded = item.quantity
        inventory = units.get(NEW, 0)
        due = book.receivables(day, {(NEW, day): mark.price})
        held = inventory * mark.price
        ceiling = step.sellable(NEW, inventory)
        if (
            units[OLD] or due + held != awarded * mark.price
            or inventory != (awarded if day >= action.credit_date else 0)
            or ceiling != (awarded if day >= LISTED else 0)
        ):
            raise ValueError("share entitlement lost or counted twice")
        path.append(dict(
            day=day, suspended=mark.suspended, mark_date=mark.source_day, mark=mark.price,
            receivable=awarded-inventory, inventory=inventory, frozen=inventory-ceiling,
            sale_ceiling=0 if mark.suspended else ceiling,
            claim_value=due, inventory_value=held, value=due+held,
        ))
    if not path or path[-1]["day"] != LISTED:
        raise ValueError("incomplete entitlement history")
    return dict(estimated=bound, quantity=awarded, closes=path, closes_sha256=replay.digest(path))


def _reconcile(con, catalog, block, days, states, past, anchor, proof):
    accounts = _accounts(con, days, states, past, anchor)
    marks, quote_hash = _marks(con, catalog, block)
    action = proof.action
    return dict(
        accounts=accounts, accounts_sha256=replay.digest(accounts),
        old_symbol=OLD, successor=NEW, last_old_quote=LAST, old_price=PRICE,
        record=RECORD, old_units=UNITS, carried_value=UNITS*PRICE,
        ratio=action.ratio, theoretical=UNITS*action.ratio,
        registered=proof.registered_date, credit_observed_at_close=action.credit_date,
        first_unrestricted=LISTED, marks_sha256=quote_hash,
        strict=_trace(action, marks),
        scenarios={bound: _trace(action, marks, bound=bound) for bound in ("floor", "ceil")},
    )


def run():
    """Read protected archives and market facts. No continuation of the account NAV."""
    proof = evidence.load_exchange()
    anchor, past, frozen, days, store, files, tape = a.current()
    if paired.study.PERIODS[:3] != SEGMENTS:
        raise ValueError("different historical segment order")
    count, states, sources = 0, {}, {}
    for label in SEGMENTS:
        with duckdb.connect(config={
            "threads": 2, "memory_limit": "3GB", "max_temp_directory_size": "0B",
        }) as con, original.market_segment(
            con, store, label, frozen["periods"][label], tape, count, states, days,
        ) as (catalog, market, block):
            if not states:
                states.update({key: paired.Account(key[-1], catalog) for key in KEYS})
            facts = suspended.sources(con, market[0], block)
            if facts.sha256 != anchor["suspensions"][label]:
                raise ValueError("changed historical settlement source")
            a.advance_accounts(con, market, facts, states, tape, block, count)
            if label == "original":
                result = _reconcile(con, catalog, block, days, states, past, anchor, proof)
            if facts.sha256 != suspended.sources(con, market[0], block).sha256:
                raise ValueError("settlement changed during replay")
            sources[label] = facts.sha256
            count += len(block)
    if (
        days != carry.verify_status() or files != replay.verified_files(store, paired.ref.RELEASE)
        or proof != evidence.load_exchange()
    ):
        raise ValueError("changed status, prices or exchange evidence")
    return dict(
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, tax_lots_verified=False,
        portfolio_continued=False, new_fills=0, cash_received=D(),
        version=VERSION, ledger=ledger.VERSION, archive=a.ARTIFACT, archive_sha256=a.SHA256,
        release=paired.ref.RELEASE, market_sha256=anchor["market_sha256"],
        status_sha256=carry.STATUS, suspensions=sources, exchange_sha256=proof.sha256,
        evidence_sha256=proof.evidence_sha256, calendar_source=proof.calendar_source,
        **result,
    )


if __name__ == "__main__":
    print(json.dumps(run(), default=str, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
