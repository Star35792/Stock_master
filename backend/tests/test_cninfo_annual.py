"""Independent A-share filing catalogue, no live HTTP or credential access."""

import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import date, datetime

import httpx
import pytest

from app.data_sources import cninfo_annual as src
from scripts.ingest import annual_evidence as store, collect_cninfo_annual as job

STOCK = "601288.SH"
ORG = "jjxt0000020"
DAY = date(2026, 3, 31)


def _record(i, **updates):
    item = str(1225056224+i)
    stamp = int(datetime(2026, 3, 31, tzinfo=src.SH).timestamp())*1000
    row = dict(
        secCode=STOCK[:6], orgId=ORG, announcementId=item,
        announcementTitle="农业银行2025年度报告摘要",
        announcementTime=stamp, adjunctUrl=f"finalpage/{DAY}/{item}.PDF", adjunctType="PDF",
    )
    return {**row, **updates}


def _page(rows, total=None):
    total = len(rows) if total is None else total
    return json.dumps(dict(
        totalAnnouncement=total, totalRecordNum=total,
        hasMore=total > src.PAGE and len(rows) == src.PAGE,
        announcements=rows,
    ))


def test_issuer_binding_excludes_name_fund_and_duplicate_identifier():
    rows = [dict(code="601288", category=k, orgId=ORG) for k in ("A股", "基金")]
    assert src.issuer(src.codes(json.dumps({"stockList": rows})), STOCK) == ORG
    assert src.issuer(rows[1:], STOCK) is None
    with pytest.raises(ValueError, match="ambiguous"):
        src.issuer(rows*2, STOCK)
    with pytest.raises(ValueError):
        src.codes('{"stockList":[],"stockList":[]}')
    with pytest.raises(ValueError):
        src.form(STOCK, ORG+"&stock=1", 1)
    assert src.form(STOCK, ORG, 1)["column"] == "sse"
    assert src.form("000001.SZ", "gssz0000001", 1)["column"] == "szse"


@pytest.mark.parametrize(("title", "year", "kind"), (
    ("农业银行2025年度报告摘要", 2025, "summary"),
    ("中国农业银行股份有限公司2025年年度报告（摘要）", 2025, "summary"),
    ("2025年年度报告", 2025, "full"),
    ("2023年年报全文", 2023, "full"),
    ("关于2024年度报告补充公告", 2024, "revision"),
    ("2023年度报告摘要（更新）", 2023, "revision"),
    ("关于控股子公司2025年年度报告的更正公告", 2025, "indirect_revision"),
    ("2025年度报告摘要（英文版）（修订）", 2025, "indirect_revision"),
    ("控股子公司2025年年度报告摘要", 2025, "other"),
    ("2025年年度报告摘要（英文版）", 2025, "other"),
    ("2024年年度报告与2025年年度报告", None, "other"),
    ("2025年半年度报告", None, "other"),
))
def test_no_guess_from_calendar_alone(title, year, kind):
    r, = src.complete([_page([_record(1, announcementTitle=title)])], STOCK, ORG)
    assert (r.day, r.year, r.kind) == (DAY, year, kind)
    assert r.url == "https://static.cninfo.com.cn/finalpage/2026-03-31/1225056225.PDF"


@pytest.mark.parametrize("bad", [
    dict(announcementTime=0), dict(announcementId="0123&"),
    dict(announcementTime=True), dict(announcementTitle=""),
])
def test_invalid_notice_is_not_quietly_dropped(bad):
    with pytest.raises(ValueError):
        src.parse(_page([_record(1, **bad)]), STOCK, ORG, 1)


def test_wrong_issuer_format_and_untrusted_attachment_not_followed():
    for bad in (dict(secCode="600000"), dict(orgId="other"), dict(adjunctUrl="../test.pdf"),
                dict(adjunctType="HTML"), dict(adjunctUrl="https://example.test/file.pdf")):
        r, = src.complete([_page([_record(0, **bad)])], STOCK, ORG)
        assert r.path is None
        with pytest.raises(ValueError, match="unverified"):
            _ = r.url


def test_multi_page_query_cannot_truncate_or_repeat_a_notice():
    first = _page([_record(i) for i in range(src.PAGE)], 61)
    last = _page([_record(60)], 61)
    assert len(src.complete([first, last], STOCK, ORG)) == 61
    for pages in ([], [first], [first, _page([_record(1)], 61)], [first, _page([])]):
        with pytest.raises(ValueError):
            src.complete(pages, STOCK, ORG)
    assert not src.complete([_page([])], STOCK, ORG)


def test_thirty_row_response_requires_a_separate_signed_pagination_plan():
    rows = [_record(i) for i in range(32)]
    initial = json.loads(_page(rows[:30], 32))
    initial.update(hasMore=True, totalpages=1)
    first, last = json.dumps(initial), _page(rows[30:], 32)
    with pytest.raises(ValueError, match="invalid_page"):
        src.parse(first, STOCK, ORG, 1, page_size=60)
    assert len(src.complete([first, last], STOCK, ORG, page_size=30)) == 32
    with pytest.raises(ValueError, match="missing"):
        src.complete([first], STOCK, ORG, page_size=30)
    with pytest.raises(ValueError, match="missing"):
        src.complete([first, _page(rows[:2], 32)], STOCK, ORG, page_size=30)
    assert job.request(STOCK, ORG, 1, index=27).key != job.request(
        STOCK, ORG, 1, index=27, page_size=30,
    ).key


def test_http_refusals_end_collection_and_never_forward_body():
    for code in (302, 403, 429, 555):
        def answer(req, code=code):
            assert str(req.url) == src.STOCKS and req.method == "GET"
            return httpx.Response(code, content=b"untrusted body")

        with httpx.Client(transport=httpx.MockTransport(answer)) as client:
            budget = [1, src.LIMIT]
            cap = job._capture(client, job.INDEX, budget)
            assert budget == [0, src.LIMIT] and not cap.raw
            assert cap.error == ("rate_limited" if code == 429 else "http_"+str(code))
            with pytest.raises(ValueError, match="budget"):
                job._capture(client, job.INDEX, budget)


def test_store_binds_directory_and_filters_unrelated_query():
    q = job.request(STOCK, ORG, 1, index=27)
    assert q.key != job.request(STOCK, ORG, 1, index=28).key

    def answer(req):
        assert req.method == "POST" and b"stock=601288%2Cjjxt0000020" in req.content
        return httpx.Response(200, json=json.loads(_page([_record(2)])))

    with httpx.Client(transport=httpx.MockTransport(answer)) as client:
        cap = job._capture(client, q, [1, src.LIMIT])
    assert cap.packet()["scope"] == "raw_only" and cap.count == 1
    assert cap.request.dataset == store.CN_REPORTS
    with pytest.raises(ValueError):
        replace(cap, count=2).packet()


def test_catalogue_budget_cannot_be_reused_for_regular_or_large_annual_pdfs():
    assert store._batch_size(store.BANK_NOTES) == 2
    assert store._batch_size(store.DOCUMENTS) == 5
    assert store._batch_size(store.CN_DIRECTORY) == store.MAX_GROUP
    assert store._rules(store.BANK_NOTES)[3] == 85_000_000


STAMP = datetime(2026, 12, 28, tzinfo=src.SH)


def _receipt(size=30, page=1, n=1, *, index=27, org=ORG, error=None, title=None):
    q = job.request(STOCK, org, page, index=index, page_size=size)
    items = [_record(i) for i in range((page-1)*size, min(n, page*size))]
    if title:
        items[0]["announcementTitle"] = title
    raw = json.dumps(dict(
        totalAnnouncement=n, totalRecordNum=n, hasMore=n > page*size, announcements=items,
    ))
    return store.Capture(q, STAMP, raw, 0 if error else len(items), error)


def _offline(monkeypatch, *pages, known=True):
    names = (STOCK,)
    issuer = dict(code=STOCK[:6] if known else "600000", category="A股", orgId=ORG)
    raw = json.dumps(dict(stockList=[issuer]))
    index = {27: store.Capture(job.INDEX, STAMP, raw, 1)}
    receipts = dict(enumerate(pages, 28))
    db = {store.CN_DIRECTORY: index, store.CN_REPORTS: receipts}
    monkeypatch.setattr(job.market, "_guard", nullcontext)
    monkeypatch.setattr(job.archive, "UNIVERSE", store.digest(names))
    monkeypatch.setattr(store, "read", lambda dataset: (names, db[dataset]))
    monkeypatch.setattr(store, "append", lambda *a: pytest.fail("unexpected write"))
    monkeypatch.setattr(job, "sleep", lambda _: None)
    monkeypatch.setattr(job, "_capture", lambda *a: pytest.fail("unexpected request"))
    return receipts


@pytest.mark.parametrize(("pages", "reason"), [
    ([_receipt(60), _receipt(title="2025年年度报告（更正）")], "mixed_page_sizes"),
    ([_receipt(60, n=61), _receipt(30, n=61)], "mixed_page_sizes"),
    ([_receipt(), _receipt(title="2025年年度报告（修订）")], "competing_page_versions"),
    ([_receipt(), _receipt(org="old1234")], "different_issuer_index_or_query"),
    ([_receipt(index=26)], "different_issuer_index_or_query"),
    ([_receipt(30, 2, 31)], "noncontiguous_pages"),
    ([_receipt(60, 2, 61)], "noncontiguous_pages"),
    ([_receipt(), _receipt(30, 2, 31)], "unexpected_extra_pages"),
    ([_receipt(30, 1, 31), _receipt(30, 2, 61)], "changed_page_count"),
    ([_receipt(60, n=61)], "incomplete_legacy_pages"),
    ([_receipt(60, n=61), _receipt(60, 2, 61, error="invalid_page")],
     "incomplete_legacy_pages"),
])
def test_ambiguous_catalogue_is_isolated_before_any_retry(monkeypatch, pages, reason):
    receipts = _offline(monkeypatch, *pages)
    jobs, proof = job._read(None, [(STOCK, 2025)], persist=True)
    assert not jobs and not proof["announcements"] and not proof["no_code"]
    successful = [batch for batch, cap in receipts.items() if not cap.error]
    assert proof["quarantined"] == {STOCK: dict(reason=reason, batches=successful)}
    assert proof["scoped_receipts"] == len(receipts)
    if pages[-1].error:
        assert proof["failed_pages"][29]["reason"] == pages[-1].error


@pytest.mark.parametrize("size", [30, 60])
def test_complete_catalogue_reads_one_size_with_per_article_batch_ids(monkeypatch, size):
    _offline(monkeypatch, _receipt(size, 1, size+1), _receipt(size, 2, size+1))
    jobs, proof = job._read(None, [(STOCK, 2025)], persist=True)
    assert [batch for _, batch in jobs[STOCK]] == [28]*size + [29]
    assert proof["pages"] == 2 and not proof["quarantined"]


def test_failed_legacy_first_page_allows_clean_restart_without_losing_receipt(monkeypatch):
    error = _receipt(60, error="invalid_page")
    receipts = _offline(monkeypatch, error)
    jobs, initial = job._read(None, [(STOCK, 2025)], persist=False)
    assert not jobs and initial["not_fetched"] == [STOCK]
    assert initial["failed_pages"][28]["page_size"] == "60"
    receipts.update({29: _receipt(30, 1, 31), 30: _receipt(30, 2, 31)})
    jobs, report = job._read(None, [(STOCK, 2025)], persist=True)
    assert report["failed_pages"] == initial["failed_pages"]
    assert report["evidence_sha256"] != initial["evidence_sha256"]
    assert report["scoped_receipts"] == 3 and report["pages"] == 2
    assert {batch for _, batch in jobs[STOCK]} == {29, 30}


@pytest.mark.parametrize(("size", "page"), [(60, 1), (30, 1), (30, 2)])
def test_retry_only_missing_current_pages_after_transport_failure(monkeypatch, size, page):
    earlier = [_receipt(30, 1, 31)] if page == 2 else []
    failed = replace(_receipt(size, page, 31, error="http_504"), raw="")
    receipts = _offline(monkeypatch, *earlier, failed)
    failed_batch = max(receipts)
    requested = []

    def response(client, query, budget):
        p = int(query.params["form"]["pageNum"])
        success = _receipt(30, p, 31)
        assert query == success.request
        requested.append(p)
        return success

    def save(group, names, *, wait):
        for cap in group:
            receipts[max(receipts)+1] = cap
        return True

    monkeypatch.setattr(job, "_capture", response)
    monkeypatch.setattr(job.archive, "_save", save)
    jobs, proof = job._read(None, [(STOCK, 2025)], persist=True)
    assert requested == list(range(page, 3))
    assert not proof["quarantined"] and not proof["not_fetched"]
    assert proof["failed_pages"][failed_batch]["reason"] == "http_504"
    assert failed_batch not in {batch for _, batch in jobs[STOCK]}
    assert len(jobs[STOCK]) == 31 and proof["pages"] == 2


def test_absent_issuer_lookup_cannot_hide_archived_pages(monkeypatch):
    receipts = _offline(monkeypatch, known=False)
    _, initial = job._read(None, [(STOCK, 2025)], persist=True)
    assert initial["no_code"] == [STOCK] and not initial["quarantined"]
    receipts[28] = _receipt()
    _, result = job._read(None, [(STOCK, 2025)], persist=True)
    assert result["quarantined"][STOCK]["reason"] == "unresolved_archived_issuer"
    assert not result["no_code"]


def test_stale_failure_does_not_veto_a_complete_current_catalogue(monkeypatch):
    failed = replace(_receipt(60, org="old1234", index=19, error="http_504"), raw="")
    _offline(monkeypatch, failed, _receipt())
    jobs, proof = job._read(None, [(STOCK, 2025)], persist=True)
    assert not proof["quarantined"] and jobs[STOCK][0][1] == 29
    assert proof["failed_pages"][28]["index"] == 19
    assert proof["failed_pages"][28]["org"] == "old1234"
