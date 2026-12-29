"""Synthetic annual revision receipts and HTTP responses. No live sources or database."""

from base64 import b64decode
from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from hashlib import sha256

import httpx
import pytest
from sqlalchemy import func, select

from scripts.ingest import collect_annual_revision as revision


def test_reviewed_scope_is_exact():
    assert revision.RAW == "stock_annual_revision_600338_v1"
    assert sum(d.size for d in revision.DOCUMENTS) == revision.MAX_BYTES == 4_937_256
    assert [d.url for d in revision.DOCUMENTS] == [
        "https://static.cninfo.com.cn/finalpage/2024-04-30/1219928355.PDF",
        "https://static.cninfo.com.cn/finalpage/2024-07-26/1220732174.PDF",
        "https://static.cninfo.com.cn/finalpage/2024-07-26/1220732166.PDF",
    ]
    with pytest.raises(ValueError, match="unreviewed"):
        revision._download(replace(revision.DOCUMENTS[0], number="123"))


@pytest.fixture
def sample(monkeypatch):
    bodies = {doc.number: b"%PDF-" + doc.number.encode() for doc in revision.DOCUMENTS}
    documents = tuple(
        replace(
            doc, size=len(bodies[doc.number]), pdf_sha256=sha256(bodies[doc.number]).hexdigest(),
        )
        for doc in revision.DOCUMENTS
    )
    calls = []

    def pages(doc, body):
        assert bodies[doc.number] == body
        result = {}
        for page, term in doc.checks:
            result[page] = result.get(page, "") + "|" + term
        return result

    @contextmanager
    def stream(method, url, *, headers, timeout, follow_redirects):
        assert method == "GET" and timeout == 20 and follow_redirects is False
        assert headers["Accept-Encoding"] == "identity"
        assert headers["Referer"] == "https://www.cninfo.com.cn/"
        doc, = (d for d in documents if d.url == url)
        calls.append(doc.number)
        yield httpx.Response(
            200, request=httpx.Request(method, url), stream=httpx.ByteStream(bodies[doc.number]),
        )

    monkeypatch.setattr(revision, "DOCUMENTS", documents)
    monkeypatch.setattr(revision, "_pages", pages)
    monkeypatch.setattr(httpx, "stream", stream)
    return bodies, calls


@pytest.fixture
def memory(sample, monkeypatch):
    calls = sample[1]
    with revision._memory(revision.ImportBatch, revision.RawVendorSnapshot) as db:
        @contextmanager
        def control(*, write=False):
            if write:
                assert calls[-1] == "lock"
            calls.append("write" if write else "read")
            with db.begin():
                yield db

        @contextmanager
        def lock(*, timeout_seconds):
            assert timeout_seconds == 10
            calls.append("lock")
            try:
                yield
            finally:
                calls.append("unlock")

        monkeypatch.setattr(revision, "_control", control)
        monkeypatch.setattr(revision, "duckdb_write_lock", lock)
        yield db


def test_default_uses_memory_and_has_no_persistent_receipts(memory, sample):
    bodies, calls = sample
    result = revision.collect()
    assert calls == list(bodies)
    assert result["status"] == "dry_run" and result["receipts"] == []
    assert result["research_only"] and not result["pit_verified"]
    assert not result["first_disclosure_verified"]
    assert result["operating_cash_flow"] == {
        "before": "388708159.34", "after": "298635315.97", "after_minus_before": "-90072843.37",
        "notice_correction_column": "90072843.37",
    }
    assert result["net_profit_attributable_to_parent"]["before"] == "-213706707.08"
    assert result["consolidated_net_profit_in_notice"]["before"] == "-219742251.32"
    assert result["total_assets"]["after_minus_before"] == "-1806682.37"
    with memory.begin():
        assert revision._read(memory) is None


def test_offline_read_and_atomic_persist_then_reuse(memory, sample):
    bodies, calls = sample
    with pytest.raises(ValueError, match="missing"):
        revision.collect(verify_only=True)
    assert calls == ["read"]
    calls.clear()
    result = revision.collect(persist=True)
    assert result["status"] == "stored"
    assert calls == ["read", *bodies, "lock", "write", "read", "unlock"]
    receipts = result["receipts"]
    assert [r["number"] for r in receipts] == list(bodies)
    assert len({r["snapshot_id"] for r in receipts}) == 3
    assert len({r["batch_id"] for r in receipts}) == 1
    with memory.begin():
        assert memory.scalar(select(func.count()).select_from(revision.ImportBatch)) == 1
        for receipt in receipts:
            row = memory.get(revision.RawVendorSnapshot, receipt["snapshot_id"])
            assert row.row_hash == revision.digest(row.raw_payload) == receipt["sha256"]
            assert row.raw_payload["source_id"] == receipt["number"]
            assert b64decode(row.raw_payload["pdf_base64"]) == bodies[receipt["number"]]
            assert row.snapshot_date > date(2024, 7, 26)
    calls.clear()
    assert revision.collect(persist=True) == {**result, "status": "reused"}
    assert revision.collect(verify_only=True) == {**result, "status": "verified"}
    assert calls == ["read", "read"]


def test_race_rechecks_under_lock_and_reuses_winner(memory, sample, monkeypatch):
    captures = revision._capture()
    expected = []

    @contextmanager
    def competing_lock(*, timeout_seconds):
        with memory.begin():
            receipts, reused = revision._append(memory, captures)
            assert not reused
            expected.extend(r.snapshot_id for r in receipts)
        sample[1].append("lock")
        yield

    monkeypatch.setattr(revision, "duckdb_write_lock", competing_lock)
    result = revision.collect(persist=True)
    assert result["status"] == "reused"
    assert [r["snapshot_id"] for r in result["receipts"]] == expected
    with memory.begin():
        assert memory.scalar(select(func.count()).select_from(revision.ImportBatch)) == 1
        assert memory.scalar(select(func.count()).select_from(revision.RawVendorSnapshot)) == 3


def test_readback_mismatch_does_not_report_success(memory, sample, monkeypatch):
    read = revision._read

    def readback(db):
        receipts = read(db)
        if sample[1][-2:] == ["write", "read"]:
            return tuple(reversed(receipts))
        return receipts

    monkeypatch.setattr(revision, "_read", readback)
    with pytest.raises(ValueError, match="after commit"):
        revision.collect(persist=True)
    assert sample[1][-3:] == ["write", "read", "unlock"]
    assert revision.collect(verify_only=True)["status"] == "verified"


def test_bytes_must_match_before_parser_receives_them(memory, sample, monkeypatch):
    bodies = sample[0]
    doc = revision.DOCUMENTS[0]
    monkeypatch.setattr(revision, "_pages", lambda *_: pytest.fail("unreviewed bytes parsed"))
    bodies[doc.number] = b"%PDF-" + b"0" * 10
    with pytest.raises(ValueError, match="unreviewed PDF"):
        revision.collect(persist=True)
    assert sample[1] == ["read", doc.number]


@pytest.mark.parametrize("mode", [
    {"persist": 1}, {"verify_only": "true"}, {"persist": True, "verify_only": True},
])
def test_reject_ambiguous_modes(memory, sample, mode):
    with pytest.raises(ValueError, match="explicit"):
        revision.collect(**mode)
    assert not sample[1]


@pytest.mark.parametrize("damage", [
    "missing", "orphan", "duplicate_id", "pdf", "endpoint", "source", "hash", "snapshot_date",
    "bad_count", "reorder", "download_date", "extra_snapshot",
])
def test_tampering_stops_even_persist_without_retry(memory, sample, damage):
    result = revision.collect(persist=True)
    with memory.begin():
        first = result["receipts"][0]
        row = memory.get(revision.RawVendorSnapshot, first["snapshot_id"])
        batch = memory.get(revision.ImportBatch, first["batch_id"])
        if damage == "missing":
            memory.delete(row)
        elif damage == "orphan":
            memory.delete(batch)
        elif damage == "duplicate_id":
            row.raw_payload = {**row.raw_payload, "source_id": revision.DOCUMENTS[1].number}
        elif damage == "pdf":
            old = row.raw_payload["pdf_base64"]
            row.raw_payload = {**row.raw_payload, "pdf_base64": "AA" + old[2:]}
            row.row_hash = revision.digest(row.raw_payload)
        elif damage == "endpoint":
            row.raw_payload = {**row.raw_payload, "endpoint": "https://example.invalid"}
            row.row_hash = revision.digest(row.raw_payload)
        elif damage == "source":
            row.source_name = "other"
        elif damage == "hash":
            row.row_hash = "0" * 64
        elif damage == "snapshot_date":
            row.snapshot_date = date(2024, 4, 30)
        elif damage == "bad_count":
            batch.accepted_count = 2
        elif damage in {"reorder", "download_date"}:
            docs = list(batch.request_params["documents"])
            if damage == "reorder":
                docs.reverse()
            else:
                docs[0] = {**docs[0], "downloaded_at_utc": "2023-01-01T00:00:00+00:00"}
            batch.request_params = {**batch.request_params, "documents": docs}
        elif damage == "extra_snapshot":
            memory.add(revision.RawVendorSnapshot(
                batch_id=batch.id, source_name=revision.SOURCE, dataset="other",
                snapshot_date=row.snapshot_date, raw_payload={}, row_hash="0" * 64,
            ))
    sample[1].clear()
    with pytest.raises(ValueError):
        revision.collect(verify_only=True)
    with pytest.raises(ValueError):
        revision.collect(persist=True)
    assert sample[1] == ["read", "read"]


def test_incomplete_capture_and_failed_transaction_leave_nothing(memory, sample, monkeypatch):
    bodies, calls = sample
    original = bodies[revision.DOCUMENTS[-1].number]
    bodies[revision.DOCUMENTS[-1].number] = original + b"!"
    with pytest.raises(ValueError, match="oversized"):
        revision.collect(persist=True)
    assert "lock" not in calls
    bodies[revision.DOCUMENTS[-1].number] = original
    pages = revision._pages

    def changed(doc, body):
        if doc == revision.DOCUMENTS[-1] and "write" in calls:
            return {}
        return pages(doc, body)

    monkeypatch.setattr(revision, "_pages", changed)
    with pytest.raises(ValueError, match="unverified filing content"):
        revision.collect(persist=True)
    assert calls[-3:] == ["lock", "write", "unlock"]
    with memory.begin():
        assert revision._read(memory) is None


@pytest.mark.parametrize("status, headers", [
    (302, {"location": "https://example.invalid"}), (206, {}), (200, {"content-encoding": "gzip"}),
    (200, {"content-length": "100000000"}),
])
def test_reject_redirects_partial_or_large_responses(monkeypatch, status, headers):
    @contextmanager
    def stream(method, url, **kwargs):
        assert kwargs["follow_redirects"] is False
        yield httpx.Response(status, headers=headers, request=httpx.Request(method, url))

    monkeypatch.setattr(httpx, "stream", stream)
    with pytest.raises((ValueError, httpx.HTTPStatusError)):
        revision._download(revision.DOCUMENTS[0])
