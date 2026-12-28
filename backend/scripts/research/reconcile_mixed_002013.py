"""Isolate 002013 rights on blocked mixed accounts. Never resume or overwrite their books."""

import gzip
import json
from contextlib import closing
from datetime import date
from decimal import Decimal as D
from hashlib import sha256
from pathlib import Path

import duckdb

from scripts.ingest import collect_002013_exchange as evidence
from scripts.research import (
    mixed_account_market as venue,
    mixed_cash_account as accounts,
    reconcile_002013_entitlement as rights,
    replay_mixed_accounts as study,
)

VERSION = "mixed_002013_entitlement_v1"
ARCHIVE = "20261228-1303-mixed-main-board-industry.json.gz"
ARCHIVE_SHA = "265d34578cbca97445d6f32edf6210883ae99bc4f078acb5da5a4e043604c732"
BODY_SHA = "dd9b7eb2dac57fb39259bcbfa06ac078a6d1960939c7b3e1e3b092905b564ba6"
INPUT_SHA = "910b4a00675da97e21f329a1c08620fa363c4722954ea79d951b94969fd2804a"
ROWS_SHA = "1bb94d9d72de11274ec361bafe4d1acbc1532d01a8b9ecb60965a99128a07b24"
MARKS_SHA = "eafbaec6d91120e8531330551a372efc7e445755ec16203fdf28a0294a7b804c"
OLD, NEW, RECORD, END = rights.OLD, rights.NEW, rights.RECORD, rights.END
ENTRY, CLOSES = date(2022, 12, 8), 523
BLOCK = f"pending succession {OLD} on {END}"
digest = venue.replay.digest


def _reference(blob, h, days):
    study.verify_plan()
    if sha256(blob).hexdigest() != ARCHIVE_SHA:
        raise ValueError("unexpected mixed-account archive")
    raw = gzip.decompress(blob)
    if sha256(raw).hexdigest() != BODY_SHA:
        raise ValueError("changed mixed-account content")
    report = json.loads(raw)
    continuous = report["continuous"]
    rows = [r for r in continuous["accounts"] if r.get("blocked") == BLOCK]
    if (
        report["version"] != study.VERSION or report["plan"] != study.PLAN
        or report["book_version"] != accounts.VERSION
        or report["fill_version"] != study.orders.VERSION
        or report["rules"] != dict(plan=study.PLAN, rank=study.ranks.VERSION)
        or report["costs"] != [model.contract() for model in study.orders.TARIFFS]
        or report["capital"] != str(accounts.INITIAL) or not report["research_only"]
        or report["data"] != h.proof or digest(h.proof) != INPUT_SHA
        or continuous["calendar_sha256"] != digest(days) or len(days) != venue.SAMPLE
        or days[CLOSES-1:CLOSES+1] != [RECORD, END] or ENTRY not in days[:CLOSES]
        or len(rows) != 4 or digest(rows) != ROWS_SHA
    ):
        raise ValueError("different account plan, calendar, market or archived failures")
    return rows


def _audit(book, row, days):
    result = book.outcome(days)
    target = 400 if book.setup.stress else 500
    fills = [f for f in book.fills if f[2] == OLD and f[1] >= ENTRY]
    lots = book.stocks.tax.lots.get(OLD, ())
    if (
        digest(result) != digest(row) or book.failure != BLOCK or book.days != days[:CLOSES]
        or len(fills) != 1 or fills[0][1] != ENTRY or fills[0][3] != target
        or book.holdings.get(OLD) != target or book.holdings.get(NEW, 0)
        or len(lots) != 1 or lots[0].acquired != ENTRY or lots[0].rights
        or lots[0].quantity != target or book.prices.get(OLD) != rights.PRICE
    ):
        raise ValueError("different entry, registered shares, tax quantity, mark or blocker")
    trade, = fills
    # Blocked rows have no archived fill hashes. These are new, reproducible replay proofs.
    return dict(
        **result, archived_row_sha256=digest(row), old_units=target, entry=trade[1],
        entry_price=trade[5], entry_cost=trade[6], entry_cash_change=trade[7],
        replayed_trades=len(book.fills), replayed_fills_sha256=digest(book.fills),
        replayed_equity_sha256=digest(book.equity), replayed_orders_sha256=digest(book.log),
        pending_orders=sum(o.symbol in (OLD, NEW) for o in book.pending),
        pending_targets=sum(s in (book.plan or {}) for s in (OLD, NEW)),
    )


def _replay(h, rows, days):
    books = [accounts.Book(accounts.Setup(
        r["name"], r["interval"], r["offset"], r["supplemental"], r["stress"],
    ), h.funds) for r in rows]

    def required():
        return set().union(*(book.required() for book in books))

    i, receipts = 0, []
    with closing(venue.batches(h, required, start=days[0])) as batches:
        for batch in batches:
            receipts.append(batch.proof)
            for d in batch.days:
                if i > CLOSES or d != days[i]:
                    raise ValueError("mixed-account calendar drift")
                session = batch.day(d)
                candidates = study.ranks.queues(*h.tape[d], h.panel[d])
                for book in books:
                    book.step(session, candidates)
                    if d < END and book.failure:
                        raise ValueError(f"different pre-exchange failure: {book.failure}")
                    if ENTRY <= d <= RECORD:
                        expected = 400 if book.setup.stress else 500
                        if book.holdings.get(OLD) != expected:
                            raise ValueError("old inventory drift after purchase")
                i += 1
                if d == END:
                    break
            if i == CLOSES+1:
                break
    if i != CLOSES+1:
        raise ValueError("incomplete mixed-account replay")
    return [_audit(b, r, days) for b, r in zip(books, rows, strict=True)], digest(receipts)


def _claims(con, catalog, days, proof, quantities):
    if (
        not proof.research_only or proof.pit_verified
        or proof.evidence_sha256 != evidence.EVIDENCE_SHA256
        or proof.action.ratio != evidence.RATIO or proof.action.source != proof.evidence_sha256
        or proof.registered_date != evidence.REGISTERED
        or proof.disclosed_date != evidence.DISCLOSED
        or proof.action.credit_date != evidence.DISCLOSED
        or proof.action.tradable_date != rights.LISTED
        or proof.action.election != "confirmed" or set(quantities) != {400, 500}
    ):
        raise ValueError("different exchange rights or opening balances")
    rights._require_clear(con, ENTRY)
    marks, quote_hash = rights._marks(con, catalog, days)
    if quote_hash != MARKS_SHA:
        raise ValueError("exchange quotes changed since the independent review")
    return {
        str(q): dict(
            old_units=q, carried_value=q*rights.PRICE, theoretical=q*proof.action.ratio,
            strict=rights._trace(proof.action, marks, quantity=q),
            scenarios={
                bound: rights._trace(proof.action, marks, bound=bound, quantity=q)
                for bound in ("floor", "ceil")
            },
        )
        for q in sorted(set(quantities))
    }


def run(h) -> dict:
    """Use verified History. Trace only the exchange claim after the original stop."""
    days = h.days[-venue.SAMPLE:]
    rows = _reference((Path("data/backtests")/ARCHIVE).read_bytes(), h, days)
    proof = evidence.load_exchange()
    h.verify_derived()
    records, batches = _replay(h, rows, days)
    scope = venue.paired.ranks.scope
    release = venue.paired.ref.RELEASE
    interval = [d for d in days if ENTRY <= d <= rights.LISTED]
    with duckdb.connect(config={
        "threads": 2, "memory_limit": "2GB", "max_temp_directory_size": "0B",
    }) as con:
        segment = venue.paired.ref.PERIODS["original"]
        venue.replay.prepare_market(con, h.store, release, segment.history, segment.end)
        catalog = scope.catalog(con)
        if catalog.sha256 != venue.paired.ranks.CATALOG:
            raise ValueError("changed main-board identities")
        scope.verify_days(con, interval)
        claims = _claims(con, catalog, interval, proof, [r["old_units"] for r in records])
        # The exchange interrupts the final batch, before its normal end-of-segment check.
        control = venue.replay.control_digest(con, segment.history, segment.end)
        if control != h.reference["periods"]["original"]["control_sha256"]:
            raise ValueError("market controls changed during the interrupted segment")
    h.verify()
    if proof != evidence.load_exchange():
        raise ValueError("exchange evidence changed during replay")
    return dict(
        version=VERSION, ledger=rights.ledger.VERSION, release=release,
        research_only=True, ex_post=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, tax_lots_verified=False, portfolio_continued=False,
        new_fills=0, cash_received=D(), archive=ARCHIVE, archive_sha256=ARCHIVE_SHA,
        body_sha256=BODY_SHA, input_sha256=INPUT_SHA, archived_rows_sha256=ROWS_SHA,
        replay_batches_sha256=batches, accounts=records, accounts_sha256=digest(records),
        archived_fills_available=False, old_symbol=OLD, successor=NEW, record=RECORD,
        last_old_quote=rights.LAST, old_price=rights.PRICE, ratio=proof.action.ratio,
        registered=proof.registered_date, credit_observed_at_close=proof.action.credit_date,
        first_unrestricted=rights.LISTED, calendar_source=proof.calendar_source,
        exchange_sha256=proof.sha256, evidence_sha256=proof.evidence_sha256,
        marks_sha256=MARKS_SHA, claims=claims,
    )
