"""Isolated actual DuckDB transactions for the annual raw capture path."""

from base64 import b64encode
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.models.raw import ImportBatch, RawVendorSnapshot
from scripts.ingest import annual_evidence as store, collect_annual_evidence as collect


@pytest.fixture()
def db():
    engine = create_engine("duckdb:///:memory:")
    with engine.begin() as conn:
        conn.execute(text("CREATE SCHEMA raw"))
        ImportBatch.__table__.create(conn)
        RawVendorSnapshot.__table__.create(conn)
    with Session(engine, autoflush=False) as session:
        yield session
    engine.dispose()


def receipt():
    return store.Capture(
        collect.statement("income", ("600519.SH",)), datetime.now(UTC)-timedelta(days=1),
        '{"request_id":"a","data":{"item":[{"item":[{"basic_eps":1.01}]}]}}', 1,
    )


@pytest.mark.parametrize("bad", [-1, "-1", "10", 1.5, None, False])
def test_invalid_size_never_credits_more_capacity(db, bad):
    c = receipt()
    with db.begin():
        batch = db.get(ImportBatch, store._append(db, [c])[0])
        batch.request_params = {**batch.request_params, "bytes": bad}
    with pytest.raises(ValueError, match="stored receipt size"), db.begin():
        store._append(db, [replace(c, raw=c.raw.replace("1.01", "1.02"))])


@pytest.mark.parametrize("dataset", [store.DOCUMENTS, store.QUARTER_PDFS, store.JINKE])
def test_pdf_duplicate_protection_between_requests_and_explicit_group_limits(db, dataset):
    first = replace(
        receipt(), request=store.Request("szse", "pdf", {"id": "one"}, dataset),
        raw=b64encode(b"%PDF-1.4\ninitial\n%%EOF").decode(),
    )
    second = replace(first, request=replace(first.request, source="eastmoney"))
    different = replace(first, raw=b64encode(b"%PDF-1.4\nrevised\n%%EOF").decode())
    with db.begin():
        ids = store._append(db, [first, first])
    assert len(ids) == 1
    with pytest.raises(ValueError, match="duplicate original"), db.begin():
        store._append(db, [different, second])
    with db.begin():
        assert store._append(db, [first]) == []
        assert list(store._captures(db, ids, dataset=dataset)) == [(ids[0], first)]
        assert len(store._append(db, [different])) == 1
    for bad in (None, [], [1, 1], [0], list(range(1, 7))):
        with pytest.raises(ValueError, match="PDFs require"):
            list(store._captures(db, bad, dataset=dataset))


@pytest.mark.parametrize(("dataset", "source", "raw"), [
    (store.QUARTER_INDEX, "cninfo", '{"announcements":[{}],"totalAnnouncement":1}'),
    (store.QUARTER_MIRRORS, "eastmoney", '{"data":{"list":[{}]}}'),
    (store.CASH_PLANS, "eastmoney", '{"result":{"data":[{}]}}'),
])
def test_distinct_receipt_groups_reject_foreign_provider_and_count(db, dataset, source, raw):
    capture = replace(receipt(), request=store.Request(source, "page", {}, dataset), raw=raw)
    with db.begin():
        ids = store._append(db, [capture])
        assert list(store._captures(db, ids, dataset=dataset)) == [(ids[0], capture)]
        assert store._append(db, [capture]) == []
    with pytest.raises(ValueError, match="record count"):
        replace(capture, count=0).packet()
    with pytest.raises(ValueError, match="invalid annual"):
        replace(capture, request=replace(capture.request, source="szse")).packet()


def test_baostock_scoped_keys_count_prior_groups_towards_limits(db, monkeypatch):
    c = replace(
        receipt(), request=store.Request("baostock", "profit", {"y": 2024}, store.BAO),
        raw='{"fields":["code"],"data":[["sz.000001"]]}',
    )
    second = replace(c, request=replace(c.request, params={"y": 2025}))
    with db.begin():
        assert len(store._append(db, [c])) == 1
    old = store._rules
    monkeypatch.setattr(store, "_rules", lambda d: (*old(d)[:2], 1, 10000))
    with db.begin():
        assert store._append(db, [c]) == []
    with pytest.raises(ValueError, match="bound"), db.begin():
        store._append(db, [second])


def test_replay_and_revisions_keep_first_observation(db):
    first = receipt()
    other = replace(first, raw=first.raw.replace('"a"', '"b"'))
    revised = replace(first, raw=first.raw.replace("1.01", "1.02"))
    with db.begin():
        assert len(store._append(db, [first, other, revised])) == 2
    with db.begin():
        assert store._append(db, [other]) == []
        assert [c for _, c in store._captures(db)] == [first, revised]


@pytest.mark.parametrize("one", (True, False))
def test_foreign_snapshot_link_is_visible_even_when_filtering_large_payloads(db, one):
    with db.begin():
        ids = store._append(db, [receipt()])
        db.execute(RawVendorSnapshot.__table__.update().values(dataset=store.DOCUMENTS))
        with pytest.raises(ValueError, match="foreign snapshot"):
            list(store._captures(db, tuple(ids) if one else None))


@pytest.mark.parametrize("one", (True, False))
@pytest.mark.parametrize("foreign", (True, False))
def test_legacy_null_snapshot_id_does_not_hide_a_misplaced_row(db, one, foreign):
    with db.begin():
        success, failure = store._append(db, [
            receipt(), replace(receipt(), raw="", count=0, error="daily_limited"),
        ])
        db.execute(text(
            "CREATE TABLE raw.legacy AS SELECT * FROM raw.vendor_snapshot UNION ALL "
            "SELECT * REPLACE (NULL AS id) FROM raw.vendor_snapshot"
        ))
        db.execute(text("DROP TABLE raw.vendor_snapshot"))
        db.execute(text("ALTER TABLE raw.legacy RENAME TO vendor_snapshot"))
        db.execute(RawVendorSnapshot.__table__.update().where(RawVendorSnapshot.id.is_(None)).values(
            batch_id=failure, dataset=store.DOCUMENTS if foreign else store.DATASET,
        ))
        with pytest.raises(ValueError, match="missing identifier|foreign snapshot"):
            list(store._captures(db, (failure,) if one else None))


def test_group_read_checks_sparse_ids_and_orphans(db):
    request = receipt()
    items = [replace(request, raw=request.raw.replace("1.01", str(i+1))) for i in range(3)]
    with db.begin():
        a, b, c = store._append(db, items)
        assert [n for n, _ in store._captures(db, (c, a))] == [a, c]
        with pytest.raises(ValueError, match="absent"):
            list(store._captures(db, (a, b, c+1)))
        db.execute(RawVendorSnapshot.__table__.update().where(
            RawVendorSnapshot.batch_id == b,
        ).values(batch_id=c+1))
        with pytest.raises(ValueError):
            list(store._captures(db))


def test_errors_do_not_discard_a_good_response(db):
    first = receipt()
    failure = replace(first, raw="", count=0, error="daily_limited")
    bad = replace(first, raw='{"data":{"item":null}}', count=0, error="rejected_data")
    with db.begin():
        assert len(store._append(db, [first, failure, bad])) == 3
    assert [c for _, c in store._captures(db)] == [first, failure, bad]


def test_tampered_snapshot_and_count_mismatch_fail_closed(db):
    c = receipt()
    with pytest.raises(ValueError, match="count mismatch"), db.begin():
        store._append(db, [c, replace(c, count=2)])
    assert not list(store._captures(db))
    store._append(db, [c])
    db.execute(text("UPDATE raw.vendor_snapshot SET row_hash='different'"))
    with pytest.raises(ValueError, match="unverified"):
        list(store._captures(db))


def test_capacity_rolls_back_whole_group(db, monkeypatch):
    with pytest.raises(ValueError, match="retention bound"), db.begin():
        monkeypatch.setattr(store, "MAX_BYTES", len(receipt().raw))
        c = receipt()
        store._append(db, [c, replace(c, raw=c.raw.replace("1.01", "1.02"))])
    assert not list(store._captures(db))


def test_daily_limit_not_retried_and_no_secret_in_error():
    calls = []

    def limited():
        calls.append(1)
        raise collect.hi.BatchError("daily_limited")

    c = collect._fetch(receipt().request, limited, len)
    assert calls == [1] and c.error == "daily_limited" and not c.raw


def test_buffer_preserves_receipts_on_lock_contention(monkeypatch):
    busy, saved = [True], []

    def append(group, names):
        if busy:
            raise collect.OperationalError(None, None, OSError("File is already open in PID"))
        saved.extend(group)
        return [len(saved)]

    monkeypatch.setattr(store, "append", append)
    buffer = collect._Buffer()
    first, second = receipt(), receipt()
    buffer([first], ())
    assert buffer.size == len(first.raw.encode())
    assert not saved
    busy.clear()
    buffer([second], ())
    assert saved == [first, second] and not buffer.waiting and not buffer.size


def test_bad_receipts_never_enter_a_full_or_busy_queue(monkeypatch):
    buffer = collect._Buffer()
    for group in ([], [receipt()] * 17, [replace(receipt(), raw="1" * 2_000_001)]):
        with pytest.raises(ValueError):
            buffer(group, ())
    assert not buffer.waiting and not buffer.size

    def denied(group, names):
        raise collect.OperationalError(None, None, OSError("invalid disk"))

    monkeypatch.setattr(store, "append", denied)
    with pytest.raises(collect.OperationalError, match="invalid disk"):
        buffer([receipt()], ())


def test_crosschecks_do_not_change_main_receipts(db):
    c = receipt()
    extra = replace(
        c, request=store.Request("eastmoney", "balance", dict(page=1), store.CHECKS),
        raw='{"result":{"data":[{"TOTAL_ASSETS":1200}]}}',
    )
    with pytest.raises(ValueError), db.begin():
        store._append(db, [c, extra])
    with db.begin():
        assert len(store._append(db, [extra])) == 1
        assert len(store._append(db, [c])) == 1
    assert [r for i, r in store._captures(db, dataset=store.CHECKS)] == [extra]
    assert [r for i, r in store._captures(db)] == [c]
