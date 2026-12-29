"""The audited no-copy exception must not admit an unverified version."""

from contextlib import nullcontext
from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace as Row

import pytest

from app.data_sources import (
    annual_mirrors as mirror,
    annual_notices as ann,
    cninfo_annual as cn,
    issuer_filing as pdf,
)
from scripts.ingest import (
    annual_evidence as store,
    annual_issuer as issuer,
    annual_issuer_market as market,
    annual_summary_copies as extra,
    collect_annual_pdfs as procure,
    collect_cninfo_annual as catalogue,
)


def _case(cninfo):
    if cninfo:
        k = "600247.SH", 2016
        path = "2017-04-29/600247_2016_nzy.pdf"
        day = date(2017, 4, 29)
        batch = 25257
    else:
        k = "600462.SH", 2024
        path = "new/2025-04-30/600462_20250430_7XES.pdf"
        day = date(2025, 4, 30)
        batch = 29721
    doc = "/disclosure/listedinfo/announcement/c/" + path
    record = ann.Notice(*k, day, "年度报告", doc, ann._SH_FILES + doc, "original_candidate")
    rows = [(record, batch)]
    return k, issuer.match(k, rows, []), rows


def test_sse_category_is_not_an_invitation_to_follow_a_report_title_or_redirect(monkeypatch):
    k, event, rows = _case(False)
    assert event.status == "no_copy"
    monkeypatch.setattr(extra, "_read", lambda *_: pytest.fail("not needed"))
    d = {k: event}
    extra.extend(d, {k: rows}, issuer._receipt)
    page, request = d[k].files
    assert page.source == "cs" and page.params["audit_only_copy"]
    assert page.params["sse_request_sha256"] == request.key
    assert d[k].status == "matched" and request.source == "sse"
    assert request.params["exchange_batch"] == 29721
    url = request.params["url"]
    assert url == ann._SH_FILES + event.official_id
    assert pdf.check("sse", url) == "https://www.sse.com.cn/"
    assert request.source in store._rules(store.DOCUMENTS)[1]
    for other in (url+"?x", url+"#a", url.replace("static.", "evil."), url.replace("c/", "c/../")):
        with pytest.raises(pdf.FilingError):
            pdf.check("sse", other)
    # An already matched copy is never reordered or replaced.
    matched = d[k]
    extra.extend(d, {}, issuer._receipt)
    assert d[k] is matched


@pytest.mark.parametrize("status", [
    "matched", "early_revision", "unresolved_first_notice", "no_exchange_record",
    "earlier_unverified_notice",
])
def test_previously_blocked_or_resolved_keys_are_unchanged(status):
    k, event, _ = _case(True)
    entry = replace(event, status=status)
    d = {k: entry}
    extra.extend(d, {}, issuer._receipt)
    assert d[k] is entry


@pytest.mark.parametrize("cninfo", [True, False])
def test_same_company_is_not_sufficient_for_a_copy(cninfo):
    k, event, rows = _case(cninfo)
    record, batch = rows[0]
    for wrong in (
        rows*2, [(record, batch+1)], [(replace(record, url=record.url+"?"), batch)],
        [(replace(record, kind="revision"), batch)],
        [(replace(record, day=date(2020, 1, 1)), batch)],
    ):
        with pytest.raises(ValueError, match="SSE summary"):
            extra.extend({k: event}, {k: wrong}, issuer._receipt)


def _catalogue(monkeypatch, k):
    batch, article = extra.CN[k]
    data = cn.Notice(
        k[0], "issuer", article, date(2017, 4, 29), "2016年年度报告摘要", 2016,
        "summary", f"finalpage/2017-04-29/{article}.PDF",
    )
    notes = [data, replace(data, kind="revision", day=date(2017, 6, 10))]
    page = Row(
        request=Row(params={"symbol": k[0]}), error=None, raw="page",
        packet=lambda: {"response_sha256": "a"*64},
    )
    master = Row(
        request=catalogue.INDEX, error=None, count=1, raw="index",
        packet=lambda: {"response_sha256": "b"*64},
    )
    monkeypatch.setattr(extra, "_read", lambda _: ({1: master}, {batch: page}))
    monkeypatch.setattr(cn, "codes", lambda _: [{"orgId": "issuer"}])
    monkeypatch.setattr(cn, "issuer", lambda *_: "issuer")
    monkeypatch.setattr(catalogue, "_plan", lambda *_: (30, {1: (batch, page)}))
    monkeypatch.setattr(cn, "complete", lambda *_, **__: notes)
    return notes


def test_cninfo_rechecks_index_report_and_earliest_revision(monkeypatch):
    k, event, rows = _case(True)
    notes = _catalogue(monkeypatch, k)
    for prior in (None, date(2017, 6, 2), date(2017, 7, 1)):
        d = {k: replace(event, invalidated=prior)}
        extra.extend(d, {k: rows}, issuer._receipt)
        assert d[k].invalidated == min(prior or date.max, notes[1].day)
        q, = d[k].files
        assert q.source == "cninfo" and q.params["url"] == notes[0].url
        assert q.params["catalogue_batch"] == 36793 and q.params["index_batch"] == 1
        assert q.params["exchange_id"] == event.official_id
        assert q.params["catalogue_sha256"] == "a"*64
    first = notes[0]
    for bad in (
        [], [first, first], [replace(first, kind="full")],
        [replace(first, issuer="other")], [replace(first, symbol="600193.SH")],
        [replace(first, article="1203429031")], [replace(first, path=None)],
        [first, replace(first, kind="revision")],
        [first, replace(first, kind="full", day=date(2017, 4, 28))],
        [replace(first, day=date(2017, 4, 28))],
    ):
        notes[:] = bad
        with pytest.raises(ValueError):
            extra.extend({k: event}, {k: rows}, issuer._receipt)


def test_late_publication_does_not_turn_into_an_earlier_signal(monkeypatch):
    k, event, rows = _case(True)
    _catalogue(monkeypatch, k)
    row = mirror.Filing(
        *k, event.day, extra.LATE[k[0]], k[0][:6] + ":" + rows[0][0].title,
        "uncertain", "2017-05-04 13:39:24:000",
    )
    for listings in (
        [], [(row, 1)], [(row, 1), (row, 1)],
        [(row, 1), (replace(row, title="another"), 2)],
        [(replace(row, status="revision"), batch) for batch in (1, 2)],
        [(replace(row, published_at="2017-04-29 15:00:00"), batch) for batch in (1, 2)],
    ):
        with pytest.raises(ValueError, match="late-copy"):
            extra.extend({k: event}, {k: rows}, issuer._receipt, mirrors={k: listings})
    directory = {k: event}
    extra.extend(directory, {k: rows}, issuer._receipt, mirrors={k: [(row, 2), (row, 1)]})
    late, primary = directory[k].files
    assert late.params["cninfo_request_sha256"] == primary.key
    assert late.params["mirror_batch"] == 1 and late.params["repeat_listing_batch"] == 2
    sample = market.Market(directory, {k: Row(day=event.day)}, date(2026, 12, 28), {})
    for when in (date(2017, 5, 2), date(2017, 5, 8)):
        assert sample.reconstructed(k[0], when) is None
        assert sample.status(k[0], when) == ("audit_only_copy", None)


def _jingneng():
    k = "600791.SH", 2023
    path = "/disclosure/listedinfo/announcement/c/new/2024-04-27/600791_20240427_9CHE.pdf"
    notice = ann.Notice(
        *k, date(2024, 4, 27), "年度报告", path, ann._SH_FILES + path, "original_candidate",
    )
    rows = [(notice, 30220)]
    d = {k: issuer.match(k, rows, [])}
    extra.extend(d, {k: rows}, issuer._receipt)
    return d


def test_public_annual_copy_does_not_approve_the_other_same_day_document():
    event = next(iter(_jingneng().values()))
    mirror, press, cninfo, sse = event.files
    assert mirror.source == "sina" and press.source == "cs"
    assert mirror.params["audit_only_copy"] is True
    assert mirror.params["sse_request_sha256"] == sse.key
    assert mirror.params["listed_cninfo_request_sha256"] == cninfo.key
    url = mirror.params["url"]
    assert pdf.check("sina", url) and url.endswith("/10114047.PDF")
    with pytest.raises(pdf.FilingError):
        pdf.check("sina", url.replace("10114047", "10114083"))


def test_issuer_filter_skips_other_hosts_and_refusal_stops_only_that_source(monkeypatch):
    d = _jingneng()
    monkeypatch.setattr(store, "path", lambda: Path("unused.duckdb"))
    monkeypatch.setattr(procure, "plan", lambda _: (d, {}, ({}, (0, 0), {}, {})))
    monkeypatch.setattr(store, "duckdb_write_lock", lambda *a, **k: nullcontext())
    calls, saved = [], []

    class FakeBuffer:
        def __call__(self, pending, names):
            saved.extend(pending)

        def flush(self, wait):
            assert wait

    def artificial(request, budget):
        calls.append(request.source)
        return Row(request=request, error="http_error")

    monkeypatch.setattr(procure.annual, "_Buffer", FakeBuffer)
    monkeypatch.setattr(procure, "_fetch", artificial)
    procure.collect([], persist=True, only_source="eastmoney")
    assert not calls
    with pytest.raises(ValueError, match="unknown"):
        procure.collect([], persist=True, only_source="untrusted")
    with pytest.raises(RuntimeError, match="stopped"):
        procure.collect([], persist=True, only_source="cninfo")
    assert calls == ["cninfo"] and [r.request.source for r in saved] == calls
