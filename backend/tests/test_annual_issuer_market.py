"""Two disclosure clocks, report identity, amended filings and separate audit cohorts."""

import base64
import json
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from app.data_sources import (
    annual_mirrors as mirror,
    annual_notices as ann,
    annual_report_text as text,
    issuer_filing as pdf,
)
from scripts.ingest import (
    annual_evidence as store,
    annual_issuer as issuer,
    annual_issuer_market as market,
    cninfo_annual_market as audit,
    collect_annual_mirrors as groups,
    collect_annual_pdfs as grab,
)
from scripts.research import disclosed_stock_market as selection

S = "600019.SH"
DAY = date(2024, 4, 27)
KEY = S, 2023


def test_batches_release_cooperative_lock_before_parsing(monkeypatch):
    steps = []

    @contextmanager
    def guard():
        steps.append("enter")
        try:
            yield
        finally:
            steps.append("release")

    def snapshots(db, ids, dataset):
        assert dataset == store.DOCUMENTS
        assert steps[-1] == "enter" and len(ids) <= store.PDF_GROUP
        return [(k, Row(i=k, raw="X")) for k in ids]

    monkeypatch.setattr(market, "_guard", guard)
    monkeypatch.setattr(store, "control", nullcontext)
    monkeypatch.setattr(market, "Session", lambda bind: nullcontext())
    monkeypatch.setattr(store, "_captures", snapshots)
    monkeypatch.setattr(market, "_sizes", lambda ids: dict.fromkeys(ids, 1))
    ids = list(range(1, market.READ_COUNT+2))
    for index, (batch, record) in enumerate(market._read(ids)):
        assert steps[-1] == "release"
        assert batch == record.i == ids[index]
    assert steps == ["enter", "release"] * 2


def test_prefetch_rejects_duplicate_headers_and_limits_bytes():
    ids = tuple(range(1, 9))
    assert list(market._partition(ids, dict.fromkeys(ids, 10_666_668))) == [ids[:5], ids[5:]]
    for bad in (0, 10_666_669, True):
        with pytest.raises(ValueError, match="size"):
            list(market._partition(ids, dict.fromkeys(ids, bad)))
    with pytest.raises(ValueError, match="duplicate"):
        list(market._partition((*ids, 1), dict.fromkeys(ids, 1)))


ARTICLE = "AN202404261234567890"
EVENT = ann.Notice(
    S, 2023, DAY, "宝钢股份2023年年度报告（摘要）", "issuer-doc", "", "original_candidate",
)
MIRROR = mirror.Filing(
    S, 2023, DAY, ARTICLE, EVENT.title, "original_candidate", "2024-04-26 18:00:00",
)
INDEX = issuer.match(KEY, [(EVENT, 5)], [(MIRROR, 7)])


def _report(y):
    return text.Report(
        S, y, D(20), D(5), D(6), {"revenue": (1,)}, {
            t: {"parent_holder_net_profit": D(5), "act_cash_flow_net": D(6)}
            for t in (y-1, y-2)
        }, adjusted_parent_profit=D(4),
    )


def _market():
    directory, originals = {}, {}
    for y in (2022, 2023):
        stamp = DAY.replace(year=y+1)
        directory[S, y] = replace(INDEX, year=y, day=stamp)
        originals[S, y] = market.Original(
            _report(y), y, "a"*64, stamp, date(2026, 12, 29), "dated",
        )
    proof = dict(
        version=market.VERSION, research_only=True, ex_post=True, pit_verified=False,
        automatic_promotion=False, directory=dict(selection=issuer.signature(directory)),
        values_sha256=market._value_digest(originals), scope_sha256=store.digest(sorted(directory)),
    )
    return market.Market(directory, originals, date(2026, 12, 29), proof)


def _veto(monkeypatch, source, when, *, reason=None):
    cases = {
        f"{S}/{y}": dict(status="same_summary_day", possible_new_revisions=[])
        for y in (2022, 2023)
    }
    cases[f"{S}/2023"] = dict(
        status=reason or ("contemporaneous_revision" if when == DAY else "same_summary_day"),
        possible_new_revisions=[(when, "123456789", 4)],
    )
    digest = store.digest(cases)
    monkeypatch.setattr(audit, "COMPARISON", digest)
    check = dict(
        comparison_sha256=digest, by_key=cases, queried=2,
        receipts=dict(receipts_sha256=audit.RECEIPTS), coverage={},
    )
    monkeypatch.setattr(audit, "_catalogue", lambda cohort: ({}, check["receipts"]))
    monkeypatch.setattr(audit, "_compare_directory", lambda *args: check)
    patched = dict(source.directory)
    patched[KEY] = replace(patched[KEY], invalidated=when)
    changes = [(f"{S}/2023", None, when, ((when, "123456789", 4),))]
    monkeypatch.setattr(audit, "SCREENED_DIRECTORY", issuer.signature(patched))
    monkeypatch.setattr(audit, "SCREEN_BINDING", dict(
        comparison_sha256=digest, changes_sha256=store.digest(changes),
    ))
    return audit.screened(source)


def test_dated_veto_never_early_never_falls_back_or_mutates_original(monkeypatch):
    original = _market()
    version = date(2024, 4, 29)
    next_day = date(2024, 4, 30)
    screened = _veto(monkeypatch, original, version)
    original.verify()
    screened.verify()
    assert screened.reconstructed(S, DAY).report.year == 2022
    assert screened.reconstructed(S, version).report.year == 2023
    assert screened.observe(S, version) is None
    assert screened.status(S, next_day, strict=False) == ("superseded", None)
    assert original.reconstructed(S, next_day).report.year == 2023
    assert screened.proof["screen"]["same_day"] == 0
    assert screened.originals is original.originals and original.directory[KEY].invalidated is None
    with pytest.raises(ValueError, match="unscreened"):
        audit.screened(screened)
    same = _veto(monkeypatch, original, DAY)
    assert same.proof["screen"]["same_day"] == 1
    assert same.status(S, date(2024, 4, 28), strict=False) == ("superseded", None)


def test_version_screen_rejects_new_population_or_conflicting_notice(monkeypatch):
    original = _market()
    with pytest.raises(ValueError, match="unresolved first announcement"):
        _veto(monkeypatch, original, DAY, reason="earlier_filing")
    with pytest.raises(ValueError, match="version window"):
        _veto(monkeypatch, original, date(2024, 4, 26))
    _veto(monkeypatch, original, DAY)
    monkeypatch.setattr(audit, "COMPARISON", "0" * 64)
    with pytest.raises(ValueError, match="notice coverage"):
        audit.screened(original)


def test_close_after_disclosure_only_and_no_receipt_time_backfill():
    m = _market()
    m.verify()
    tomorrow = date(2024, 4, 28)
    assert m.observe(S, tomorrow) is None
    assert m.reconstructed(S, DAY).report.year == 2022
    assert m.reconstructed(S, tomorrow).report.year == 2023
    assert m.reconstructed(S, date(2025, 4, 30)).report.year == 2023
    assert m.reconstructed(S, date(2025, 5, 1)) is None
    m.directory[KEY] = replace(INDEX, invalidated=tomorrow)
    assert m.reconstructed(S, tomorrow).report.year == 2023
    assert m.reconstructed(S, date(2024, 4, 29)) is None
    with pytest.raises(ValueError, match="changed issuer"):
        m.verify()


def test_historical_name_requires_exact_simultaneous_copy_and_article():
    symbol, year, d = "002717.SZ", 2016, date(2017, 3, 14)
    item = ann.Notice(
        symbol, year, d, "岭南园林：2016年年度报告摘要", "1203154297",
        "https://disc.static.szse.cn/disc/disk01/finalpage/2017-03-14/1203154297.PDF",
        "historical_name",
    )
    article = mirror.Filing(
        symbol, year, d, "AN201703130404792386", item.title, "original_candidate",
        "2017-03-13 22:05:59:000",
    )

    def find(f):
        return issuer.match((symbol, year), [(item, 1)], [(f, 2)])

    result = find(article)
    assert result.status == "matched" and len(result.files) == 2
    assert {q.params["historical_name"] for q in result.files} == {"岭南园林"}
    for change in (
        dict(article=ARTICLE), dict(title="其他"), dict(published_at="2017-03-15 10:00:00"),
        dict(status="revision"), dict(day=date(2017, 3, 15)),
    ):
        assert not find(replace(article, **change)).files


def test_visible_but_unverified_new_filing_prevents_using_an_old_report():
    m = _market()
    m.directory[KEY] = issuer.match(KEY, [], [(MIRROR, 7)])
    assert m.reconstructed(S, DAY).report.year == 2022
    assert m.status(S, date(2024, 4, 29), strict=False) == ("no_exchange_record", None)
    m.directory[KEY] = INDEX
    del m.originals[KEY]
    assert m.reconstructed(S, date(2024, 4, 29)) is None


@pytest.mark.parametrize("key", ["prior", "scope", "flag"])
def test_tampered_nested_values_or_scope_stopped_before_decisions(key):
    m = _market()
    if key == "prior":
        m.originals[KEY].report.prior[2022]["parent_holder_net_profit"] = D(-9)
    elif key == "scope":
        del m.directory[KEY]
    else:
        m.proof["pit_verified"] = True
    with pytest.raises(ValueError, match="changed issuer"):
        selection.project({}, m, strict=False)


def test_prior_watch_persists_after_exit_from_lists_without_earlier_visibility():
    class Close(dict):
        trends = {S: None}

    pick = Row(symbol=S, industry="火电" if "火电" in selection.policy.ORDINARY
               else min(selection.policy.ORDINARY))
    menus = {d: Row(day=d, close=Close(income=(), value=(pick,) if i == 1 else ()))
             for i, d in enumerate((DAY, date(2024, 4, 29), date(2024, 4, 30)))}
    m = _market()
    local, review = selection.project(menus, m)
    assert not any(local.values())
    assert review["watch"] == {"not_verified_locally": 2}
    historical, coverage = selection.project(menus, m, strict=False)
    assert not historical[DAY] and coverage["documents"] == 1
    assert historical[date(2024, 4, 30)][S].level == 5
    assert coverage["shortlisted"]["value"] == {"available": 1}
    assert coverage["watch"]["available"] == 2


def test_ambiguous_first_notice_and_later_disclosure_have_different_consequences():
    correction = replace(EVENT, kind="revision", day=date(2024, 6, 1))
    amended = issuer.match(KEY, [(EVENT, 5), (correction, 8)], [(MIRROR, 7)])
    assert amended.files == INDEX.files and amended.invalidated == correction.day
    assert not issuer.match(KEY, [(EVENT, 5)]*2, [(MIRROR, 7)]).files
    conflict = issuer.match(KEY, [(EVENT, 5)], [(replace(MIRROR, status="revision"), 7)])
    assert not conflict.files
    earlier = issuer.match(KEY, [(EVENT, 5)], [(replace(MIRROR, day=date(2024, 3, 1)), 7)])
    assert earlier.status == "earlier_unverified_notice" and not earlier.files
    with pytest.raises(ValueError, match="foreign issuer"):
        issuer.match(KEY, [(EVENT, 5)], [(replace(MIRROR, symbol="600001.SH"), 7)])


def test_even_a_hash_matched_title_correction_is_quarantined():
    title = "宝钢股份2023年年度报告摘要（标题修订）"
    first = replace(EVENT, title=title, kind="revision", document_id="600019_1.pdf")
    other = replace(MIRROR, title="宝钢股份:"+title, status="revision")
    case = issuer.match(KEY, [(first, 5)], [(other, 7)])
    assert case.status == "unresolved_first_notice"
    q, = case.files
    assert q.kind == "quarantined_title_revision"
    payload = base64.b64encode(b"%PDF-1.4\nannual\n%%EOF").decode()
    cap = store.Capture(q, datetime(2026, 12, 29, tzinfo=UTC), payload, 1)
    with pytest.raises(text.ReportError, match="unresolved_first_notice"):
        market._parse(case, 11, cap)
    with pytest.raises(ValueError, match="not matched"):
        market._parse(replace(case, status="matched"), 11, cap)
    assert not issuer.match(KEY, [(first, 5)], [(other, 7), (other, 8)]).files
    assert not issuer.match(KEY, [(first, 5)], [(MIRROR, 7)]).files


def _raw(title, *, codes, column=mirror.SUMMARY):
    item = dict(
        art_code=ARTICLE, codes=[dict(stock_code=x[:6]) for x in codes],
        notice_date="2024-04-27 00:00:00", title=title, eiTime=MIRROR.published_at,
        columns=[dict(column_code=column)],
    )
    return json.dumps(dict(
        success=1, data=dict(total_hits=1, list=[item], page_size=100, page_index=1),
    ))


@pytest.mark.parametrize("label", [
    "2023年年度报告（摘要）", "2023年年度报告_摘要", "2023年度报告摘要", "2023年年报摘要",
])
def test_public_copies_use_the_correct_issuer_and_report_type(label):
    raw = _raw(label, codes=[S])
    assert mirror.complete([raw], 2023, (S,))[0][1].status == "original_candidate"
    raw = _raw("2023年可持续发展报告摘要", codes=[S])
    assert not mirror.complete([raw], 2023, (S,))
    raw = _raw(label+"(英文版)", codes=[S])
    assert mirror.complete([raw], 2023, (S,))[0][1].status == "uncertain"


def test_multiple_issuer_revision_veto_is_independent_of_grouping_and_page_totals():
    symbols = ("600001.SH", S)
    raw = _raw(EVENT.title+"（更正）", codes=symbols)
    assert mirror.parse(raw, 2023, symbols, 1) == (1, 1, 1)
    rows = mirror.complete([raw], 2023, symbols)
    assert [(f.symbol, f.status) for _, f in rows] == [(s, "revision") for s in symbols]
    assert mirror.complete([raw], 2023, (S,)) == (rows[1],)
    raw = _raw(EVENT.title, codes=symbols)
    assert all(f.status == "uncertain" for _, f in mirror.complete([raw], 2023, symbols))


def test_same_day_copy_outside_annual_category_needs_exact_title_and_day():
    raw = _raw("宝钢股份:"+EVENT.title, codes=[S], column="other")
    assert mirror.parse_day(raw, EVENT)[1][0].status == "original_candidate"
    assert mirror.parse_day(raw, replace(EVENT, title="2023年年度报告摘要"))[1][0].status != (
        "original_candidate"
    )
    with pytest.raises(ValueError, match="foreign filing"):
        mirror.parse_day(raw, replace(EVENT, day=date(2024, 4, 28)))


def test_implicit_summary_needs_explicit_type_on_both_sites_and_no_extra_codes():
    n = replace(EVENT, title="测试股份有限公司2023年度报告")
    title = "测试:"+n.title
    raw = _raw(title, codes=[S])
    assert mirror.parse_day(raw, n)[1][0].status == "original_candidate"
    assert not mirror.complete([raw], 2023, (S,))
    assert not mirror.parse_day(_raw(title, codes=[S], column="full_report"), n)[1]
    assert not mirror.parse_day(_raw("其他"+title, codes=[S]), EVENT)[1]
    assert mirror.parse_day(_raw(title, codes=[S, "600001.SH"]), n)[1][0].status == "uncertain"
    with pytest.raises(ValueError, match="unverified"):
        mirror.parse_day(raw, replace(n, kind="uncertain"))


def test_special_review_requires_exact_article_code_date_directory_and_content(monkeypatch):
    article, info = next(iter(mirror.REVIEWED.items()))
    symbol, fiscal = info["symbol"], info["fiscal_year"]
    day = date.fromisoformat(info["announced"])
    n = ann.Notice(
        symbol, fiscal, day, info["title"], info["exchange_id"], "", "original_candidate",
    )
    page = json.loads(_raw("601225:"+n.title, codes=[symbol], column="001001001001001"))
    item = page["data"]["list"][0]
    item.update(art_code=article, notice_date=f"{day} 00:00:00", eiTime=f"{day} 00:01:00")
    row, = mirror.parse_day(json.dumps(page), n)[1]
    assert row.status == "original_candidate"
    assert not mirror.parse_day(json.dumps(page), replace(n, document_id="other"))[1]
    item["art_code"] = ARTICLE
    assert not mirror.parse_day(json.dumps(page), n)[1]
    case = issuer.match((symbol, fiscal), [(n, 1)], [(row, 2)])
    q, = case.files
    assert q.params["review"] == info
    content = base64.b64encode(b"%PDF-1.4\nfake\n%%EOF").decode()
    cap = store.Capture(q, datetime(2026, 12, 29, tzinfo=UTC), content, 1)
    monkeypatch.setattr(market, "_metadata", lambda *a: "dated")
    monkeypatch.setattr(text, "extract", lambda _: (info["legal_name"]+"\f")*26)
    with pytest.raises(text.ReportError, match="changed_reviewed_copy"):
        market._parse(case, 9, cap)


def test_overlapping_issuer_page_stops_before_network_or_persistence(monkeypatch):
    other = groups.request((2023, ("600001.SH", S)), 1)
    cap = Row(request=other)
    monkeypatch.setattr(groups, "_prior", lambda: ((S,), {other.key: (1, cap)}))
    monkeypatch.setattr(groups, "_group", lambda *a, **k: pytest.fail("should not fetch"))
    with pytest.raises(ValueError, match="unknown filing"):
        groups._read([KEY], collect=True)


def test_legal_name_requires_same_title_copy_and_matches_cover(monkeypatch):
    company = "宝山钢铁股份有限公司"
    event = replace(EVENT, kind="named_candidate", title=company+"2023年年度报告摘要")
    m = replace(MIRROR, title="宝钢股份:"+event.title)
    for bad in ([], [(MIRROR, 7)], [(m, 7), (m, 8)], [(replace(m, status="uncertain"), 7)]):
        assert not issuer.match(KEY, [(event, 5)], bad).files
    case = issuer.match(KEY, [(event, 5)], [(m, 7)])
    q, = case.files
    assert q.params["legal_name"] == company and q.params["mirror_batch"] == 7
    content = base64.b64encode(b"%PDF-1.4\nannual\n%%EOF").decode()
    cap = store.Capture(q, datetime(2026, 12, 29, tzinfo=UTC), content, 1)
    monkeypatch.setattr(market, "_metadata", lambda *a: "dated")
    monkeypatch.setattr(text, "parse_issuer", lambda *a: _report(2023))
    monkeypatch.setattr(text, "extract", lambda _: "其他公司\f"+company)
    with pytest.raises(text.ReportError, match="wrong_issuer_cover"):
        market._parse(case, 9, cap)
    monkeypatch.setattr(text, "extract", lambda _: company+"\f")
    assert market._parse(case, 9, cap).batch_id == 9


def test_pdf_source_limited_retries_and_unmatched_requests_fail(monkeypatch):
    q = INDEX.files[0]
    body = b"%PDF-1.4\nannual\n%%EOF"
    budget = dict(attempts=3, space=grab.MAX_BODY)
    monkeypatch.setattr(grab, "sleep", lambda _: None)
    monkeypatch.setattr(pdf, "fetch", lambda *a: body)
    cap = grab._fetch(q, budget)
    assert budget["attempts"] == 2 and cap.raw == base64.b64encode(body).decode()
    monkeypatch.setattr(market, "_metadata", lambda body, day: "undated")
    monkeypatch.setattr(text, "extract", lambda body: "")
    monkeypatch.setattr(text, "parse_issuer", lambda *a: _report(2023))
    cap = replace(cap, observed=datetime(2026, 12, 29, tzinfo=UTC))
    assert market._parse(INDEX, 1, cap).batch_id == 1
    with pytest.raises(ValueError, match="not matched"):
        market._parse(replace(INDEX, official_batch=2), 1, cap)
    with pytest.raises(ValueError, match="predates"):
        market._parse(INDEX, 1, replace(cap, observed=datetime(2022, 1, 1, tzinfo=UTC)))
    with pytest.raises(ValueError, match="budget"):
        grab._fetch(q, budget)


@pytest.mark.parametrize("suffix", ["?url=x", "#file", "/extra", "%3f", "/../file.pdf"])
def test_no_uncontrolled_path_or_redirect(suffix):
    assert pdf.check("eastmoney", MIRROR.url).startswith("https://")
    with pytest.raises(pdf.FilingError):
        pdf.check("eastmoney", MIRROR.url+suffix)


def test_pdf_timestamp_is_a_veto_not_a_receipt(monkeypatch):
    monkeypatch.setattr(market, "PdfReader", lambda _: Row(metadata=Row(
        creation_date=datetime(2024, 4, 27, 17, tzinfo=UTC),
    )))
    with pytest.raises(text.ReportError, match="later_pdf_timestamp"):
        market._metadata(b"example", DAY)
    monkeypatch.setattr(market, "PdfReader", lambda _: Row(metadata=None))
    assert market._metadata(b"example", DAY) == "undated"
