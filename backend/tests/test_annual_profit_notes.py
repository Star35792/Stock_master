"""Offline FY25 dispute evidence. All sample values and payloads are synthetic."""

import json
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace

import httpx
import pytest

from app.data_sources import annual_profit_notes as notes, issuer_filing
from app.data_sources.annual_report_text import ReportError
from scripts.ingest import annual_evidence as store, collect_annual_profit_notes as job

SYMBOL = "000520.SZ"
DAY = datetime(2026, 12, 25, tzinfo=UTC)
PDF = b"%PDF-1.7\nsample\n%%EOF"


@pytest.fixture
def raw(monkeypatch):
    names = tuple(notes.EDITIONS)
    pages, reports, issuers = {}, {}, []
    for symbol, case in notes.EDITIONS.items():
        original = PDF.replace(b"sample", symbol.encode())
        monkeypatch.setitem(notes._LAYOUTS, symbol, replace(
            notes._LAYOUTS[symbol], digest=sha256(original).hexdigest(),
        ))
        org = "test" + symbol[:6]
        issuers.append(dict(code=symbol[:6], category="A股", orgId=org))
        query = job.catalogue.request(symbol, org, 1, index=15)
        when = datetime.fromisoformat(case.day).replace(tzinfo=store.SH)
        row = dict(
            secCode=symbol[:6], orgId=org, announcementId=case.article,
            announcementTime=int(when.timestamp()) * 1000, announcementTitle="2025年年度报告",
            adjunctType="PDF", adjunctUrl=f"finalpage/{case.day}/{case.article}.PDF",
        )
        doc = dict(totalAnnouncement=1, totalRecordNum=1, hasMore=False, announcements=[row])
        pages[case.catalogue] = store.Capture(query, DAY, json.dumps(doc), 1)
    directory = store.Capture(job.catalogue.INDEX, DAY, json.dumps({"stockList": issuers}), 3)
    view = names, {15: directory}, pages, reports

    def append(group, selected):
        assert selected == names
        for item in group:
            assert item.request.dataset == store.PROFIT_NOTES
            item.packet()
            reports[len(reports) + 100] = item

    monkeypatch.setattr(job.archive, "UNIVERSE", store.digest(names))
    monkeypatch.setattr(job, "_read", lambda: view)
    monkeypatch.setattr(job.archive, "_save", append)
    monkeypatch.setattr(job, "sleep", lambda n: None)
    return view


def test_no_implicit_fetch_and_each_original_at_most_once(raw, monkeypatch):
    calls = []

    def get(symbol):
        calls.append(symbol)
        return PDF.replace(b"sample", symbol.encode())

    monkeypatch.setattr(notes, "fetch", get)
    assert not job.collect()["complete"] and not calls
    with pytest.raises(ValueError, match="missing consolidated"):
        job.load(verify_tables=True)
    out = job.collect(persist=True)
    assert out["complete"] and out["research_only"] and not out["strategy_input"]
    assert out["diagnostic_only"] and not out["automatic_promotion"] and not out["pit_verified"]
    assert out == job.collect(persist=True) == job.load() and calls == sorted(notes.EDITIONS)
    for symbol, result in out["editions"].items():
        assert result["catalogue_batch"] == notes.EDITIONS[symbol].catalogue
        assert result["pdf_sha256"] == sha256(PDF.replace(b"sample", symbol.encode())).hexdigest()
    raw[-1][888] = raw[-1][100]
    with pytest.raises(ValueError, match="competing"):
        job.load()


@pytest.mark.parametrize("key,value", [
    ("announcementTitle", "2025年年度报告（更正后）"), ("announcementTitle", "2025年年度报告摘要"),
    ("announcementTitle", "2024年年度报告"), ("announcementId", "1234567890"),
    ("secCode", "000001"), ("orgId", "other"), ("announcementTime", 1777379000000),
    ("adjunctUrl", "https://example.test/issuer.pdf"),
])
def test_catalogue_mismatch_stops_before_network(raw, key, value, monkeypatch):
    monkeypatch.setattr(notes, "fetch", lambda _: pytest.fail("unexpected network"))
    batch = notes.EDITIONS[SYMBOL].catalogue
    receipt = raw[2][batch]
    doc = json.loads(receipt.raw)
    doc["announcements"][0][key] = value
    raw[2][batch] = replace(receipt, raw=json.dumps(doc))
    with pytest.raises(ValueError):
        job.collect(persist=True)


def test_original_must_match_catalogue_and_index_batches(raw):
    pages = raw[2]
    i = notes.EDITIONS[SYMBOL].catalogue
    pages[99999] = pages.pop(i)
    with pytest.raises(ValueError, match="wrong date"):
        job.load()
    pages[i] = pages.pop(99999)
    raw[1][888] = raw[1].pop(15)
    with pytest.raises(ValueError, match="index"):
        job.load()


def test_refusal_saves_only_error_and_halts(raw, monkeypatch):
    def refuse(symbol):
        assert symbol == SYMBOL
        raise issuer_filing.FilingError("http_555")

    monkeypatch.setattr(notes, "fetch", refuse)
    result = job.collect(persist=True)
    assert not result["complete"] and result["base64_bytes"] == 0
    assert result["failures"] == {100: {"symbol": SYMBOL, "reason": "http_555"}}
    assert raw[-1][100].raw == "" and raw[-1][100].count == 0
    with pytest.raises(ValueError, match="refused"):
        job.collect(persist=True)


def test_partial_success_preserves_receipts_and_resumes_only_missing(raw, monkeypatch):
    calls = []

    def fetch(symbol):
        calls.append(symbol)
        if len(calls) == 2:
            raise issuer_filing.FilingError("network_error")
        return PDF.replace(b"sample", symbol.encode())

    monkeypatch.setattr(notes, "fetch", fetch)
    first = job.collect(persist=True)
    assert not first["complete"] and list(first["editions"]) == [SYMBOL]
    final = job.collect(persist=True)
    assert calls == [SYMBOL, "600354.SH", "600354.SH", "603828.SH"]
    assert final["complete"] and final["failures"] == first["failures"]
    assert final["editions"][SYMBOL] == first["editions"][SYMBOL]
    assert len(raw[-1]) == 4


def test_three_originals_have_a_separate_size_and_count_limit(raw, monkeypatch):
    limit = store._rules(job.KIND)
    assert limit[1:] == (("cninfo",), 9, 80_000_004)
    assert len(notes.EDITIONS) == 3 and notes.MAX_BYTES == 20_000_000
    monkeypatch.setattr(notes, "fetch", lambda _: pytest.fail("budget exhausted"))
    monkeypatch.setattr(notes, "MAX_BYTES", notes.MAX_BYTES + 2)
    with pytest.raises(ValueError, match="remaining budget"):
        job.collect(persist=True)


@pytest.mark.parametrize("code,body,headers,error", [
    (302, b"", {"location": "https://example.org"}, "http_302"),
    (429, b"", {}, "http_429"), (403, b"", {}, "http_403"),
    (200, PDF, {"content-type": "text/html"}, "unexpected_content_type"),
    (200, PDF, {"content-length": "20000001"}, "invalid_length"),
    (200, PDF, {"content-length": "5000"}, "truncated"),
    (200, PDF, {"content-encoding": "gzip"}, "invalid_encoding"),
    (200, b"<html>denied", {}, "invalid_pdf"), (200, PDF, {}, None),
])
def test_bounded_fixed_https_and_refusal(monkeypatch, code, body, headers, error):
    def handler(request):
        assert request.method == "GET" and str(request.url) == notes.EDITIONS[SYMBOL].url
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(code, stream=httpx.ByteStream(body), headers={
            "content-type": "application/pdf", **headers,
        })

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(notes.httpx, "stream", client.stream)
        if error:
            with pytest.raises(issuer_filing.FilingError, match=error):
                notes.fetch(SYMBOL)
        else:
            with pytest.raises(issuer_filing.FilingError, match="unverified_edition"):
                notes.fetch(SYMBOL)
            monkeypatch.setitem(notes._LAYOUTS, SYMBOL, replace(
                notes._LAYOUTS[SYMBOL], digest=sha256(PDF).hexdigest(),
            ))
            assert notes.fetch(SYMBOL) == PDF
            monkeypatch.setattr(notes, "MAX_BYTES", len(PDF) - 1)
            with pytest.raises(issuer_filing.FilingError, match="oversize"):
                notes.fetch(SYMBOL)
        with pytest.raises(issuer_filing.FilingError, match="unexpected_issuer"):
            notes.fetch("002001.SZ")


_TABLE = """四、利润总额（亏损总额以“－”号填列）  -1,700.25 900.25
减：所得税费用  -200.15 300.00
五、净利润（净亏损以“－”号填列） -1,500.10 600.25
（一）按经营持续性分类
1.持续经营净利润（净亏损以“－”号填列） -1,500.10 600.25
2.终止经营净利润（净亏损以“－”号填列）
（二）按所有权归属分类
1.归属于母公司股东的净利润（净亏损以“－”号填列） -1,600.10 650.25
2.少数股东损益（净亏损以“－”号填列） 100.00 -50.00
六、其他综合收益的税后净额
"""


@pytest.fixture
def verify(monkeypatch):
    def run(symbol="600354.SH", change=None, *, original=PDF):
        spec = replace(notes._LAYOUTS[symbol], pages=125, digest=sha256(PDF).hexdigest())
        monkeypatch.setitem(notes._LAYOUTS, symbol, spec)
        title = spec.issuer + "2025年年度报告"
        labels = "合并利润表\n2025年1—12月\n单位：元   币种：人民币\n项目 附注 2025年度 2024年度\n"
        table = _TABLE
        pages = {1: title + "\n公司代码：" + symbol[:6]}
        if symbol == SYMBOL:
            pages[spec.identity] = "股票简称 测试股份 股票代码 " + symbol[:6]
            pages[spec.currency] = "本公司以人民币为记账本位币。"
            labels = "3、合并利润表\n单位：元\n项目 2025年度 2024年度\n"
            table = table.replace("-1,600.10 650.25", "-1,500.10 600.25")
            table = table.replace("100.00 -50.00", "")
        pages[spec.header] = title + "\n" + labels + "一、营业总收入 2500.00 3000.00"
        pages[spec.header + 1] = title + "\n" + table
        if change:
            old, new = change
            assert any(old in body for body in pages.values())
            pages = {i: body.replace(old, new) for i, body in pages.items()}

        def page(i):
            def extract_text(*, extraction_mode):
                assert extraction_mode == "layout"
                return pages[i]
            return SimpleNamespace(extract_text=extract_text)

        doc = SimpleNamespace(is_encrypted=False, pages=[page(i + 1) for i in range(spec.pages)])
        monkeypatch.setattr(notes, "PdfReader", lambda _: doc)
        return notes.verify(original, symbol)

    return run


def test_consolidated_net_profit_has_two_distinct_owners_and_two_years(verify):
    report = verify()
    assert report.net_profit.current == Decimal("-1500.10")
    assert report.net_profit.prior == Decimal("600.25")
    assert report.parent_holder_net_profit.current == Decimal("-1600.10")
    assert report.minority_profit.prior == Decimal("-50.00")
    assert report.income_tax_expense.current == Decimal("-200.15")
    assert report.ownership_sum_verified and report.discontinued_profit.current is None
    assert report.unit == "元" and report.currency == "人民币"
    assert report.values_page == report.header_page + 1
    assert verify("603828.SH", ("-200.15", "附注七、76 -200.15")).net_profit == report.net_profit
    with pytest.raises(ReportError, match="unverified_edition"):
        verify(original=PDF.replace(b"sample", b"changed"))


def test_printed_blanks_are_distinct_from_zero_and_missing_lines(verify):
    report = verify(SYMBOL)
    assert report.minority_profit == notes.Pair(None, None)
    assert not report.ownership_sum_verified
    assert report.parent_holder_net_profit == report.net_profit
    with pytest.raises(ReportError, match="unverified_profit_rows"):
        verify(SYMBOL, ("2.少数股东损益", ""))
    with pytest.raises(ReportError, match="unverified_currency"):
        verify(SYMBOL, ("本公司以人民币为记账本位币。", "本公司以美元为记账本位币。"))


@pytest.mark.parametrize("change", [
    ("2025年年度报告", "2025年年度报告（修订）"), ("2025年年度报告", "2025年年度报告摘要"),
    ("600354", "600000"), ("合并利润表", "母公司利润表"),
    ("2025年度 2024年度", "2024年度 2025年度"), ("单位：元", "单位：万元"),
    ("币种：人民币", "币种：港元"), ("2025年1—12月", "2025年1—6月"),
    ("（二）按所有权归属分类", "（二）按所有权归属分类\n母公司利润表"),
    ("-200.15", "200.15"), ("-1,600.10", "1,600.10"), ("650.25", "650.24"),
    ("100.00 -50.00", ""), ("-50.00", "—"), ("-50.00", "-50.00 0.00"),
    ("1.归属于母公司股东", "1.归属于母公司普通股股东"),
    ("2.少数股东损益", "2.少数股东损益\n2.少数股东损益"),
])
def test_no_vendor_value_can_rescue_an_unverified_statement(verify, change):
    with pytest.raises(ReportError):
        verify(change=change)
