"""Offline exchange page contracts, revision labels and incomplete search results."""

import json
from contextlib import contextmanager
from dataclasses import replace
from datetime import date

import httpx
import pytest

from app.data_sources import annual_legacy, annual_notices as api

SH = api.Plan("SH", 2023)
SZ = api.Plan("SZ", 2023)


def _row(plan, i):
    day = f"{plan.year + 1}-04-30"
    if plan.venue == "SH":
        code = str(600000 + i)
        return {
            "TITLE": f"测试股份{i}：{plan.keyword} ", "SECURITY_CODE": code, "SSEDATE": day,
            "URL": f"/disclosure/listedinfo/announcement/c/new/{day}/{code}_20240430_XX.pdf",
            "BULLETIN_HEADING": "定期报告", "BULLETIN_TYPE": "年报摘要",
        }
    return {
        "secCode": [f"{i + 1:06}"], "secName": ["测试"], "title": "测试：" + plan.keyword,
        "publishTime": day + " 00:00:00", "annId": 1200000000 + i,
        "attachPath": f"/disc/disk03/finalpage/{plan.year + 1}-04-29/file-{i}.PDF",
    }


def test_star_fiscal_path_still_requires_an_exact_issuer_year_and_publication():
    plan = api.Plan("SH", 2019)
    path = "/disclosure/listedinfo/bulletin/star/c/688029_2019_nzy.pdf"
    row = dict(_row(plan, 0), SECURITY_CODE="688029", URL=path)
    assert api._notices(plan, row)[0].day == date(2020, 4, 30)
    for bad in (path.replace("688029", "688099"), path.replace("2019", "2020"), path + "?q"):
        with pytest.raises(api.NoticeError, match="invalid_attachment"):
            api._notices(plan, dict(row, URL=bad))
    with pytest.raises(api.NoticeError, match="wrong_year"):
        api._notices(plan, dict(row, SSEDATE="2019-04-30"))


def test_ambiguous_digit_sequence_is_not_a_fiscal_year():
    assert api.annual_title("测试公司92023年年度报告摘要", 2023) is None
    assert api.annual_title("测试公司2023年度业绩公告(年度报告摘要)", 2023) == ("测试公司", "")
    assert api.annual_title("测试公司2023年度业绩公告", 2023) is None


def test_sh_summary_category_identifies_title_shared_with_full_report():
    data = _data(SH, 2)
    data.update(productId="600000", keyWord="年度报告")
    summary, full = data["result"]
    summary.update(TITLE="测试股份有限公司2023年度报告")
    full.update(
        TITLE=summary["TITLE"], SECURITY_CODE="600000", BULLETIN_TYPE="年报",
        URL=summary["URL"].replace("XX.pdf", "YY.pdf"),
    )

    def read():
        return api.issuer_page(json.dumps(data), SH, "600000.SH", category=True)

    count, (item,) = read()
    assert count == 2 and item.document_id == summary["URL"] and item.kind == "original_candidate"
    for title in ("测试股份有限公司2022年度报告", "测试公司关于子公司2023年年度报告",
                  "测试股份有限公司2023年度报告更正"):
        summary["TITLE"] = title
        assert read()[1][0].kind != "original_candidate"
    summary.update(
        TITLE="测试股份有限公司2023年年度报告", URL=summary["URL"].replace("6000", "6010"),
    )
    assert read()[1][0].kind == "uncertain"
    data.update(keyWord="摘要")
    with pytest.raises(api.NoticeError, match="wrong_query"):
        read()


def test_company_name_beyond_ticker_requires_secondary_validation():
    sz = dict(_row(SZ, 0), title="测试：深圳测试股份有限公司2023年年度报告摘要")
    assert api._notices(SZ, sz)[0].kind == "named_candidate"
    assert api._notices(SZ, dict(sz, secName=["其他"]))[0].kind == "uncertain"
    sh = dict(_row(SH, 0), TITLE="上海测试股份有限公司2023年年度报告摘要",
              BULLETIN_HEADING="临时公告", BULLETIN_TYPE="其它")
    assert api._notices(SH, sh)[0].kind == "named_candidate"
    assert api._notices(SH, dict(sh, SECURITY_CODE="600001"))[0].kind == "uncertain"


def _data(plan, total=1, page=1):
    start = (page - 1) * plan.size
    rows = [_row(plan, i) for i in range(start, min(start + plan.size, total))]
    if plan.venue == "SH":
        query = api.params(plan, page)
        return {
            **{k: v for k, v in query.items() if not k.startswith("pageHelp.")},
            "result": rows,
            "pageHelp": {
                "total": total, "pageCount": (total + plan.size - 1) // plan.size,
                "data": rows, "pageSize": plan.size, "pageNo": page,
                "beginPage": page, "endPage": page, "cacheSize": 1,
            },
        }
    return {"announceCount": total, "data": rows}


def _parse(data, plan, page=1):
    return api.parse(json.dumps(data), plan, page)


@pytest.mark.parametrize("key,pin", annual_legacy.REPORTS.items())
def test_nonstandard_summary_identity_bound_to_single_annual_category(key, pin):
    plan = api.Plan("SH", key[1])
    data = _data(plan, 1)
    data.update(productId=key[0][:6], keyWord="摘要")
    row = data["result"][0]
    row.update(
        TITLE=pin.title, SECURITY_CODE=key[0][:6], SSEDATE=pin.day, URL=pin.path,
    )
    item = api.historical_summary(json.dumps(data), plan, key[0], category=False)
    assert item.document_id == pin.path and item.kind == "historical_summary"
    row["TITLE"] += "（已修订）"
    with pytest.raises(api.NoticeError, match="unmatched_historical"):
        api.historical_summary(json.dumps(data), plan, key[0], category=False)
    row.update(TITLE=pin.title, BULLETIN_TYPE="年报")
    assert api.historical_summary(json.dumps(data), plan, key[0], category=False) is None


def test_renamed_security_needs_exact_original_id_and_single_security():
    plan = api.Plan("SZ", 2016)
    row = _row(plan, 2716)
    row.update(secName=["岭南股份"], title="岭南园林：2016年年度报告摘要", annId=1203154297)
    item, = api._notices(plan, row)
    assert item.kind == "historical_name"
    row["secCode"].append("000001")
    row["secName"].append("其他")
    assert api._notices(plan, row)[0].kind == "uncertain"
    row.update(secCode=["002717"], secName=["岭南股份"], annId=1203154298)
    assert api._notices(plan, row)[0].kind == "uncertain"
    assert annual_legacy.has_name("证券简称：岭南园林\n公司简介", "岭南园林")
    assert not annual_legacy.has_name("证券简称：岭南园林其他", "岭南园林")
    assert not annual_legacy.has_name("其他公司\f股票简称：岭南园林", "岭南园林")


def test_bounded_whole_year_plans_and_request_contract():
    plans = api.plans()
    assert len(plans) == len(set(plans)) == 20
    assert plans[0] == api.Plan("SH", 2016) and plans[-1] == api.Plan("SZ", 2025)
    assert api.params(SZ, 3) == {
        "seDate": ["2024-01-01", "2024-12-31"], "pageSize": 50, "pageNum": 3,
        "searchKey": ["2023年年度报告摘要"], "channelCode": ["listedNotice_disc"],
    }
    assert api.params(SH, 2) == {
        "beginDate": "2024-01-01", "endDate": "2024-12-31", "productId": "",
        "isPagination": "true", "securityType": "0101,120100,020100,020200,120200",
        "keyWord": "2023年年度报告摘要", "pageHelp.pageNo": 2, "pageHelp.pageSize": 100,
        "pageHelp.beginPage": 2, "pageHelp.endPage": 2, "pageHelp.cacheSize": 1,
    }


@pytest.mark.parametrize("venue, year", [("HK", 2023), ("SZ", 2015), ("SH", 2026), ("SH", 2020.0)])
def test_reject_unknown_scope(venue, year):
    with pytest.raises(api.NoticeError, match="invalid_plan"):
        api.Plan(venue, year)


@pytest.mark.parametrize("page", [0, -1, True, 1.0, 101])
def test_invalid_page(page):
    with pytest.raises(api.NoticeError, match="invalid_page"):
        api.params(SH, page)


def test_sh_old_paths_and_issuer_identity():
    plan = api.Plan("SH", 2016)
    data = _data(plan, 4)
    first, changed, affiliate, mismatch = data["result"]
    first["URL"] = "/disclosure/listedinfo/announcement/c/2017-04-30/600000_2016_nzy.pdf"
    changed["TITLE"] += "（更正版）"
    affiliate.update(
        TITLE="中国平安：平安银行股份有限公司2016年年度报告摘要",
        BULLETIN_TYPE="其它", BULLETIN_HEADING="临时公告",
    )
    mismatch["SECURITY_CODE"] = "600888"
    page = _parse(data, plan)
    assert page.row_count == 4 and page.total == 4 and page.pages == 1
    assert [n.kind for n in page.notices] == [
        "original_candidate", "revision", "uncertain", "uncertain",
    ]
    item = page.notices[0]
    assert item.symbol == "600000.SH" and item.title == first["TITLE"]
    assert item.document_id == first["URL"]
    assert item.url == "https://static.sse.com.cn" + first["URL"]
    assert api.validated_rows(json.dumps(data), plan, 1) == tuple(data["result"])


def test_historical_attachment_code_disagreement_is_not_an_initial_filing():
    from app.data_sources import annual_notices as source

    row = dict(
        SECURITY_CODE="601360", SSEDATE="2017-03-30", TITLE="江南嘉捷2016年年度报告摘要",
        BULLETIN_HEADING="定期报告", BULLETIN_TYPE="年报摘要",
        URL="/disclosure/listedinfo/announcement//c/2017-03-30/601313_2016_nzy.pdf",
    )
    item, = source._notices(source.Plan("SH", 2016), row)
    assert item.kind == "uncertain" and item.document_id == row["URL"]


def test_sz_distinguishes_attachment_path_day_expands_codes_and_keeps_source_row():
    data = _data(SZ)
    row = data["data"][0]
    row.update(secCode=["000001", "200001"], secName=["测试", "测试B"])
    page = _parse(data, SZ)
    notices = api.complete(SZ, {1: page})
    assert page.row_count == page.total == 1 and len(notices) == 2
    first, second = notices
    assert first.symbol == "000001.SZ" and second.symbol == "200001.SZ"
    assert first.day == date(2024, 4, 30) and first.document_id == "1200000000"
    assert first.url == "https://disc.static.szse.cn" + row["attachPath"]
    assert first.kind == "original_candidate" and second.kind == "uncertain"
    assert api.validated_rows(json.dumps(data), SZ, 1) == (row,)


@pytest.mark.parametrize("title, kind", [
    ("测试：2023年年度报告摘要（更正后）", "revision"),
    ("测试：2023年年度报告摘要（更新）", "revision"),
    ("测试：2023年年度报告摘要-修订稿", "revision"),
    ("测试：2023年年度报告摘要（已取消）", "cancelled"),
    ("测试：2023年年度报告摘要（修订后已取消）", "cancelled"),
    ("其他：2023年年度报告摘要", "uncertain"),
    ("测试：子公司2023年年度报告摘要", "uncertain"),
    ("测试：关于2023年年度报告摘要的公告", "uncertain"),
    ("测试：2023年年度报告摘要（英文版）", "uncertain"),
    ("测试：2022年年度报告摘要", "uncertain"),
    ("测试：2023 年年度报告摘要 ", "original_candidate"),
])
def test_conservative_title_label(title, kind):
    data = _data(SZ, 2)
    data["data"][0]["title"] = title
    item = _parse(data, SZ).notices[0]
    assert item.title == title and item.kind == kind


def test_multiple_apparent_originals_are_not_collapsed_or_certified():
    data = _data(SZ, 3)
    for row in data["data"]:
        row["secCode"] = ["000001"]
    data["data"][0]["title"] += "（修正版）"
    result = api.complete(SZ, [_parse(data, SZ)])
    assert [n.kind for n in result] == ["revision", "uncertain", "uncertain"]
    assert len({n.document_id for n in result}) == 3


@pytest.mark.parametrize("plan", [SH, SZ])
def test_preserve_non_stock_code_but_never_label_original(plan):
    data = _data(plan)
    if plan == SH:
        row = data["result"][0]
        row["SECURITY_CODE"] = "110001"
        row["URL"] = row["URL"].replace("600000", "110001")
    else:
        data["data"][0]["secCode"] = ["110001"]
    assert _parse(data, plan).notices[0].kind == "uncertain"


@pytest.mark.parametrize("plan", [SH, SZ])
def test_same_page_document_repetition_or_missing_row_fails(plan):
    data = _data(plan, 2)
    rows = data["result"] if plan == SH else data["data"]
    rows[1] = dict(rows[0])
    with pytest.raises(api.NoticeError, match="duplicate_document"):
        _parse(data, plan)
    rows.pop()
    with pytest.raises(api.NoticeError, match="wrong_row_count"):
        _parse(data, plan)


@pytest.mark.parametrize("plan", [SH, SZ])
def test_complete_accepts_unsorted_page_input_and_rejects_gaps_overlaps_or_total_drift(plan):
    total = plan.size + 2
    a, b = (_parse(_data(plan, total, p), plan, p) for p in (1, 2))
    assert len(api.complete(plan, [b, a])) == total
    assert len(api.complete(plan, {2: b, 1: a})) == total
    for pages in (
        [a], [b], [a, a], [a, b, b], [a, replace(b, total=total + 1)],
        {1: b, 2: a}, [a, replace(b, notices=a.notices[:2])],
        [a, replace(b, notices=(replace(b.notices[0], day=date(2024, 5, 1)), b.notices[1]))],
        [a, replace(b, row_count=3)], [a, replace(b, plan=api.Plan(plan.venue, 2020))],
    ):
        with pytest.raises(api.NoticeError):
            api.complete(plan, pages)


@pytest.mark.parametrize("key, value", [
    ("beginDate", "2024-02-01"), ("keyWord", "其他"), ("securityType", ""),
    ("pageNo", 2), ("pageCount", 2), ("pageSize", 99), ("total", True), ("data", []),
])
def test_sh_envelope_must_match_echoed_query_and_help(key, value):
    data = _data(SH)
    target = data if key in data else data["pageHelp"]
    target[key] = value
    with pytest.raises(api.NoticeError):
        _parse(data, SH)


@pytest.mark.parametrize("plan, key, value", [
    (SH, "URL", "https://example.invalid/document.pdf"),
    (SH, "URL", "/disclosure/listedinfo/announcement/c/new/2024-01-01/../bad.pdf"),
    (SH, "URL", "/disclosure/listedinfo/announcement/c/2024-02-30/600000_a.pdf"),
    (SH, "SECURITY_CODE", "1234"), (SH, "SSEDATE", "2023-12-31"),
    (SZ, "attachPath", "//outside.example/disc/disk03/finalpage/2024-01-02/file.pdf"),
    (SZ, "attachPath", "/disc/disk03/finalpage/2024-01-02/file.pdf?redirect=http://bad"),
    (SZ, "secCode", ["000001", "000001"]), (SZ, "secCode", []), (SZ, "annId", True),
    (SZ, "title", "2022年年度报告摘要"), (SZ, "publishTime", "2024-02-30 00:00:00"),
])
def test_unverified_records_fail_page(plan, key, value):
    data = _data(plan)
    rows = data["result"] if plan == SH else data["data"]
    rows[0][key] = value
    with pytest.raises(api.NoticeError):
        api.validated_rows(json.dumps(data), plan, 1)


@pytest.mark.parametrize("raw", [
    "", "{}", "[]", "null", "NaN", '{"a": 1, "a": 2}', '{"data":[],"announceCount":1}',
    '{"data":[],"announceCount":0}', pytest.param("字" * (api.MAX_BYTES // 3 + 1), id="oversize"),
])
def test_bad_raw(raw):
    with pytest.raises(api.NoticeError):
        api.parse(raw, SZ, 1)


@pytest.mark.parametrize("plan", [SH, SZ])
@pytest.mark.parametrize("case", ["ok", "redirect", "large", "truncated", "bad_utf8", "rate"])
def test_fetch_preserves_raw_and_has_bounded_safe_transport(monkeypatch, plan, case):
    raw = " \n" + json.dumps(_data(plan), ensure_ascii=False) + "\n"
    body = {"large": b"x" * (api.MAX_BYTES + 1), "bad_utf8": b"\xff"}.get(case, raw.encode())
    status = {"redirect": 302, "rate": 429}.get(case, 200)

    @contextmanager
    def stream(method, url, **kwargs):
        assert method == ("GET" if plan == SH else "POST")
        assert url == plan.url and kwargs["follow_redirects"] is False
        assert kwargs["params" if plan == SH else "json"] == api.params(plan, 1)
        assert kwargs["headers"]["Referer"].startswith("https://www.")
        headers = {"content-length": str(len(body) + 1)} if case == "truncated" else {}
        yield httpx.Response(
            status, headers=headers, request=httpx.Request(method, url),
            stream=httpx.ByteStream(body),
        )

    monkeypatch.setattr(httpx, "stream", stream)
    if case == "ok":
        assert api.fetch(plan, 1) == raw
    else:
        with pytest.raises(api.NoticeError) as error:
            api.fetch(plan, 1)
        if case == "rate":
            assert error.value.reason == "rate_limited"
