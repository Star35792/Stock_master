"""The independent notes have their own size, source and edition boundaries."""

import base64
from datetime import UTC, datetime
from hashlib import sha256

import httpx
import pytest

from app.data_sources import abc_loan_notes as abc, issuer_filing
from scripts.ingest import annual_evidence as store, collect_abc_loan_notes as job


def test_editions_are_issuer_specific_and_fit_the_entire_budget():
    assert tuple(abc.EDITIONS) == tuple(range(2021, 2026))
    total = 0
    for y, edition in abc.EDITIONS.items():
        assert edition.url.startswith("https://www.abchina.com/")
        assert edition.referrer.rsplit("/", 1)[0] == edition.url.rsplit("/", 1)[0]
        assert f"/a-announcement/{y+1}03/" in edition.url
        assert edition.day.startswith(str(y+1))
        assert 0 < edition.size <= abc.MAX_BYTES
        assert len(bytes.fromhex(edition.digest)) == 32
        total += 4*((edition.size+2)//3)
    _, sources, attempts, budget = store._rules(job.KIND)
    assert sources == ("abchina",) and total < budget and attempts == 12


def test_exact_bytes_only(monkeypatch):
    y, original = 2024, b"%PDF-sample\n%%EOF"
    from dataclasses import replace
    mock = replace(abc.EDITIONS[y], digest=sha256(original).hexdigest(), size=len(original))
    monkeypatch.setitem(abc.EDITIONS, y, mock)
    abc.verify_payload(original, y)
    with pytest.raises(issuer_filing.FilingError):
        abc.verify_payload(original.replace(b"sample", b"change"), y)

    def answer(req):
        assert req.headers["Referer"] == mock.referrer
        assert str(req.url) == mock.url
        return httpx.Response(200, stream=httpx.ByteStream(original))

    with httpx.Client(transport=httpx.MockTransport(answer)) as client:
        monkeypatch.setattr(abc.httpx, "stream", client.stream)
        assert abc.fetch(y) == original


def test_catalogue_cannot_substitute_a_bank_pdf_for_a_summary():
    body = b"%PDF-1.7\ntest\n%%EOF"
    q = store.Request("abchina", "bank_consolidated_loan_notes", {}, job.KIND)
    cap = store.Capture(q, datetime.now(UTC), base64.b64encode(body).decode(), 1)
    assert cap.packet()["pdf_sha256"] == sha256(body).hexdigest()
    with pytest.raises(ValueError):
        store.Capture(
            store.Request("abchina", q.kind, {}, store.DOCUMENTS), cap.observed, cap.raw, 1,
        ).packet()
    with pytest.raises(ValueError, match="explicit"):
        list(store._captures(None, (1, 2, 3), dataset=job.KIND))


def test_bank_notes_fail_closed_on_missing_companion(monkeypatch):
    monkeypatch.setattr(job, "_requests", lambda: ((), {2024: (None, "")}))
    monkeypatch.setattr(job, "_stored", lambda _: ({}, {}, 0, 0))
    result = job.load()
    assert result["diagnostic_only"] and not result["strategy_input"] and not result["complete"]
    with pytest.raises(ValueError, match="missing companion"):
        job.load(verify_tables=True)
