"""Hermetic exchange evidence tests. No app database, HTTP access or live issuer pages."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from hashlib import sha256

import pytest
from sqlalchemy import func, select

from app.backtest.cash_actions import UnresolvedAction, resolve
from scripts.ingest import collect_002013_exchange as x


@pytest.fixture
def sources(monkeypatch):
    docs = []
    bodies = {}
    for doc, prefix in zip(x.DOCUMENTS, ("申报期为", "", "公司于"), strict=True):
        text = "|".join(doc.checks)
        if prefix:
            key = "2023年2月17日" if doc.number == "1215964209" else "2023年4月13日"
            text = text.replace(key, prefix+key)
        body = ("%PDF-"+text).encode()
        docs.append(replace(doc, size=len(body), pdf_sha256=sha256(body).hexdigest()))
        bodies[doc.url] = body
    monkeypatch.setattr(x, "DOCUMENTS", tuple(docs))
    monkeypatch.setattr(x, "issuer_text", lambda body: body.decode())
    monkeypatch.setattr(x, "_body", lambda url, *, byte_limit: bodies[url])
    digest = x.digest([x.digest(x._payload(doc, bodies[doc.url])) for doc in docs])
    monkeypatch.setattr(x, "EVIDENCE_SHA256", digest)
    return bodies


@pytest.fixture
def scratch(monkeypatch, sources):
    calls = []
    with x._memory(x.ImportBatch, x.RawVendorSnapshot, x.Security, x.TradingCalendar) as db:
        with db.begin():
            for symbol, raw, listed, ended, source in (
                (x.OLD, x.OLD, date(2004, 7, 5), x.END, "baostock_status"),
                (x.NEW, "600372", date(2001, 7, 6), None, "hithink_finance"),
            ):
                db.add(x.Security(
                    symbol=symbol, raw_symbol=raw, exchange=symbol[-2:], currency="CNY",
                    name="synthetic", security_type="stock", list_date=listed,
                    delist_date=ended, source_name=source,
                ))
            for exchange in ("SH", "SZ"):
                for day in x.CHECK_DAYS:
                    db.add(x.TradingCalendar(
                        exchange=exchange, trade_date=day, is_open=True,
                        source_name="derived_market_daily_bar",
                    ))

        @contextmanager
        def control(*, write=False):
            if write:
                assert calls[-1] == "lock"
            calls.append("write" if write else "read")
            with db.begin():
                yield db

        @contextmanager
        def guard(*, timeout_seconds):
            assert timeout_seconds == 10
            calls.append("lock")
            try:
                yield
            finally:
                calls.append("unlock")

        monkeypatch.setattr(x, "_control", control)
        monkeypatch.setattr(x, "duckdb_write_lock", guard)
        yield db, calls


def test_default_is_disposable_and_offline_loader_never_backfills(scratch):
    db, calls = scratch
    result = x.collect()
    assert result["status"] == "dry_run" and not result["market_verified"]
    assert result["documents"] == 3 and result["evidence_sha256"] == x.EVIDENCE_SHA256
    assert not calls
    with pytest.raises(ValueError, match="missing reviewed"):
        x.load_exchange()
    assert calls == ["read"]
    assert not db.scalar(select(func.count()).select_from(x.ImportBatch))


def test_market_view_receipts_lock_and_idempotent_replay(scratch, monkeypatch):
    db, calls = scratch
    report = x.collect(persist=True)
    assert report["status"] == "stored"
    assert calls == ["read", "lock", "write", "read", "unlock"]
    monkeypatch.setattr(x, "_capture", lambda: pytest.fail("unexpected refetch"))
    loaded = x.load_exchange()
    assert loaded.research_only and not loaded.pit_verified
    assert loaded.calendar_source == "derived_market_daily_bar"
    assert loaded.sha256 == report["sha256"] and len(loaded.sha256) == 64
    assert loaded.evidence_sha256 == x.EVIDENCE_SHA256
    assert len({r.snapshot_id for r in loaded.receipts}) == 3
    assert len({r.batch_id for r in loaded.receipts}) == 3
    assert loaded.registered_date == date(2023, 4, 13)
    assert loaded.disclosed_date == date(2023, 4, 14)
    a = loaded.action
    assert a.symbol == "002013.SZ" and a.successor == "600372.SH"
    assert a.ratio == D("0.6647") and a.election == "confirmed" and not a.cash_per_share
    assert a.record_date == date(2023, 3, 16) and a.effective_date == date(2023, 3, 17)
    assert a.credit_date == loaded.disclosed_date and a.tradable_date == date(2023, 4, 19)
    assert a.election_source == loaded.receipts[0].sha256
    with pytest.raises(UnresolvedAction, match="fractional"):
        resolve(a, 200, day=x.END)
    for bound, expected in (("floor", 132), ("ceil", 133)):
        item = resolve(a, 200, day=x.END, bound=bound)
        assert item.quantity == expected and item.estimated == bound
    assert x.collect(persist=True) == {**report, "status": "reused"}
    assert calls.count("write") == 1
    assert db.scalar(select(func.count()).select_from(x.RawVendorSnapshot)) == 3
    assert db.scalar(select(func.count()).select_from(x.ImportBatch)) == 3
    assert not db.scalar(select(func.count()).select_from(x.Security).where(
        x.Security.symbol.not_in((x.OLD, x.NEW)),
    ))


def test_recheck_issuer_text_and_dated_security_terms_even_with_known_hash(sources, monkeypatch):
    first, terms, completion = x.DOCUMENTS
    for doc, field in (
        (first, "没有投资者"), (terms, "0.6647"), (completion, "2023年4月19日"),
    ):
        body = sources[doc.url]
        monkeypatch.setattr(
            x, "issuer_text", lambda b, field=field: b.decode().replace(field, "changed"),
        )
        with pytest.raises(ValueError, match="terms"):
            x._check_pdf(doc, x._payload(doc, body))
    monkeypatch.setattr(x, "issuer_text", lambda body: body.decode())
    monkeypatch.setattr(x, "RATIO", D("0.6648"))
    with pytest.raises(ValueError, match="projected"):
        x._check_pdf(terms, x._payload(terms, sources[terms.url]))
    with pytest.raises(ValueError, match="bytes"):
        x._row(first, sources[first.url][:-1]+b"?")


def test_failed_third_document_rolls_back_all_packets(scratch):
    db, _ = scratch
    first, second, (last, stamp) = x._capture()
    bad = {**last, "rows": [{**last["rows"][0], "pdf_base64": "bad!"}]}
    with pytest.raises(ValueError, match="PDF"), db.begin():
        x._append(db, (first, second, (bad, stamp)))
    with db.begin():
        assert x._read(db) == ()


@pytest.mark.parametrize("problem", [
    "raw", "batch", "cross_dataset", "duplicate", "market", "day", "late", "orphan",
])
def test_partial_archive_tampering_or_control_drift_never_reaches_research(scratch, problem):
    db, _ = scratch
    with db.begin():
        x._append(db, x._capture())
    with db.begin():
        row = db.scalar(select(x.RawVendorSnapshot))
        batch = db.get(x.ImportBatch, row.batch_id)
        if problem == "raw":
            row.raw_payload = {**row.raw_payload, "rows": []}
        elif problem == "batch":
            batch.accepted_count = 0
        elif problem in ("duplicate", "cross_dataset"):
            db.add(x.RawVendorSnapshot(
                batch_id=row.batch_id, source_name=row.source_name,
                dataset=row.dataset if problem == "duplicate" else "other_dataset",
                snapshot_date=row.snapshot_date, raw_payload=row.raw_payload, row_hash=row.row_hash,
            ))
        elif problem == "late":
            batch.request_params = {
                **batch.request_params, "downloaded_at_utc": "2099-01-01T00:00:00+00:00",
            }
        elif problem == "orphan":
            db.delete(row)
        elif problem == "market":
            db.scalar(select(x.Security).where(x.Security.symbol == x.OLD)).delist_date = None
        elif problem == "day":
            db.scalar(select(x.TradingCalendar)).is_open = False
    with pytest.raises(ValueError):
        x.load_exchange()
    with pytest.raises(ValueError):
        x.collect(persist=True)


def test_competing_writer_reuses_the_complete_archive_inside_lock(scratch):
    db, _ = scratch
    packets = x._capture()
    with db.begin():
        first = x._append(db, packets)
    with db.begin():
        second = x._append(db, x._capture())
    assert first == second and second == x.load_exchange().receipts
