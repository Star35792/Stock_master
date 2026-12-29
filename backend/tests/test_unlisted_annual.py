"""Synthetic archive and statements only. No network and no persistent database."""

import base64
import json
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import create_engine, text

from app.data_sources import unlisted_annual as src
from app.models.raw import ImportBatch, RawVendorSnapshot
from scripts.ingest import annual_evidence as store, collect_unlisted_annual as job

BODY = b"%PDF-1.4\nsynthetic\n%%EOF"


def envelope(page):
    rows = [
        dict(NUM=str(n), URL=f"/other/{n}.pdf", TITLE=f"other {n}",
             SECURITY_CODE="-", DISCLOSE_DATE="2021-07-01")
        for n in range(25 * (page - 1) + 1, 25 * page + 1)
    ]
    for row in rows:
        i = int(row["NUM"]) - 44
        if i in src.DOCUMENTS:
            row.update(URL=f"{src.PREFIX}{i}.pdf", TITLE=src.ISSUER + src.DOCUMENTS[i])
    return dict(
        sqlId=src.SQL_ID, isPagination="true", actionErrors=[], fieldErrors={}, result=rows,
        pageHelp=dict(
            pageNo=page, beginPage=page, endPage=page, pageSize=25, pageCount=14,
            cacheSize=1, total=326, data=rows,
        ),
    )


def page_json(page):
    return json.dumps(envelope(page), ensure_ascii=False)


def test_legacy_directory_validates_both_pages_and_three_distinct_titles():
    assert src.params(2)["ISZB"] == "0"
    assert src.directory({2: page_json(2), 3: page_json(3)})["document_rows"] == {
        3: 47, 4: 48, 8: 52,
    }
    with pytest.raises(src.ArchiveError):
        src.params(2.0)
    with pytest.raises(src.ArchiveError):
        src.directory({2: page_json(2)})
    with pytest.raises(src.ArchiveError):
        src.parse_page(page_json(3), 2)
    with pytest.raises(src.ArchiveError):
        src.parse_page('{"result": [], "result": []}', 2)


@pytest.mark.parametrize("key,value", [
    ("SECURITY_CODE", "600248"), ("NUM", "46"), ("DISCLOSE_DATE", "2021-06-29"),
    ("TITLE", src.ISSUER + "2020年年度报告摘要"), ("URL", src.PREFIX + "4.pdf"),
    ("URL", "//other.example/file.pdf"), ("TITLE", src.ISSUER + "2021年年度报告"),
])
def test_mismatched_legacy_identity(key, value):
    obj = envelope(2)
    obj["result"][21][key] = value
    with pytest.raises(src.ArchiveError):
        src.directory({2: json.dumps(obj), 3: page_json(3)})


def test_inconsistent_pagination_or_duplicate_document():
    for field, value in (("total", 325), ("data", []), ("cacheSize", True)):
        obj = envelope(3)
        obj["pageHelp"][field] = value
        with pytest.raises(src.ArchiveError):
            src.directory({2: page_json(2), 3: json.dumps(obj)})
    obj = envelope(3)
    obj["result"][5]["TITLE"] = src.ISSUER + src.DOCUMENTS[3]
    with pytest.raises(src.ArchiveError):
        src.directory({2: page_json(2), 3: json.dumps(obj)})


def tables():
    header = "2020 年 1—12 月\n单位：元 币种：人民币\n项目 附注 2020年度 2019年度\n"
    pages = dict.fromkeys(range(1, 186), "other")
    pages[1] = f"2020年年度报告1/185公司代码：600247公司简称：退市成城{src.ISSUER}2020年年度报告"
    pages[2] = "尤尼泰振青会计师事务所（特殊普通合伙）为本公司出具了无法表示意见的审计报告"
    pages[52] = f"{src.AUDIT_ID}{src.ISSUER}全体股东：一、无法表示意见"
    pages[6] = """主要会计数据 单位：元 币种：人民币 主要会计数据 2020年 2019年
营业收入 10.00 1.00 2.00 3.00
归属于上市公司股东的净利润 -4.00 1.00 2.00 3.00
经营活动产生的现
金流量净额 3.00 1.00 2.00 3.00"""
    pages[7] = """2020年末 2019年末
归属于上市公司股东的净资产 -
6.00 1.00 2.00 3.00
总资产 1,000.00 1.00 2.00 3.00
基本每股收益(元/股) -0.04 1.00 2.00 3.00"""
    pages[56] = f"""中国·青岛二〇二一年六月二十九日 二、财务报表
合并资产负债表
2020年12月31日 编制单位：{src.ISSUER} 单位：元 币种：人民币
项目 附注 2020年12月31日 2019年12月31日
货币资金 七、(1) 11.00 1.00"""
    pages[57] = "资产总计 1,000.00 10.00"
    pages[59] = """负债合计 1,005.00 9.00
归属于母公司所有者权益（或股东权益）合计 -6.00 -1.00
少数股东权益 1.00 2.00
所有者权益（或股东权益）合计 -5.00 1.00
负债和所有者权益（或股东权益）总计 1,000.00 10.00
母公司资产负债表
负债合计 9,999.00 2.00"""
    pages[62] = "合并利润表\n" + header + "其中：营业收入 七、(61) 10.00 2.00"
    pages[63] = """四、利润总额（亏损总额以“－”号填列） -4.00 -1.00
减：所得税费用 七、(76) 1.00
五、净利润（净亏损以“－”号填列） -5.00 -1.00
1.归属于母公司股东的净利润（净亏损以“-”号填列） -4.00 -1.00
2.少数股东损益（净亏损以“-”号填列） -1.00 0.00"""
    pages[64] = "（一）基本每股收益(元/股) -0.04 -0.01\n母公司利润表"
    pages[66] = "合并现金流量表\n" + header
    pages[67] = """经营活动现金流入小计 6.00 2.00
经营活动现金流出小计 3.00 1.00
经营活动产生的现金流量净额 3.00 1.00"""
    pages[68] = """投资活动产生的现金流量净额 -2.00 1.00
筹资活动产生的现金流量净额
四、汇率变动对现金及现金等价物的影响
五、现金及现金等价物净增加额 1.00 2.00
加：期初现金及现金等价物余额 10.00 8.00"""
    pages[69] = "六、期末现金及现金等价物余额 11.00 10.00\n母公司现金流量表"
    return pages


@pytest.mark.parametrize("p,old,new", [
    (1, "600247", "600248"), (2, "无法表示意见", "无保留意见"),
    (52, "0576", "0578"), (56, "二十九日", "三十日"), (56, "单位：元", "单位：万元"),
    (57, "1,000.00", "1,001.00"), (59, "1,005.00 ", ""), (62, "2020年度", "2021年度"),
    (63, "-5.00", "5.00"), (64, "母公司利润表", "利润表"),
    (66, "人民币", "美元"), (67, "3.00", "4.00"), (68, "影响", "影响 1.00"),
    (69, "11.00", "15.00"), (7, "-0.04", "-0.05"),
])
def test_statement_boundaries_amounts_and_signature(p, old, new):
    pages = tables()
    pages[p] = pages[p].replace(old, new)
    with pytest.raises(src.ArchiveError):
        src._verify(pages)


@pytest.fixture()
def synthetic(monkeypatch):
    class Page:
        def __init__(self, contents):
            self.extract_text = lambda: contents

    reader = SimpleNamespace(is_encrypted=False, pages=[Page(t) for t in tables().values()])
    monkeypatch.setattr(src, "PdfReader", lambda _: reader)
    monkeypatch.setattr(src, "PDF_SHA256", sha256(BODY).hexdigest())
    monkeypatch.setattr(src, "fetch_page", page_json)
    monkeypatch.setattr(src, "fetch_pdf", lambda: BODY)
    monkeypatch.setattr(job, "sleep", lambda _: None)
    return reader


def test_preview_and_known_edition_only(monkeypatch, synthetic):
    monkeypatch.setattr(job, "_read", lambda: pytest.fail("preview accessed DB"))
    monkeypatch.setattr(store, "append", lambda *_: pytest.fail("preview wrote receipts"))
    result = job.collect(preview=True)
    assert result["complete"] and result["preview"] and result["research_only"]
    flags = "strategy_eligible", "pit_verified", "eastmoney_replacement"
    assert not any(result[k] for k in flags)
    values = result["amounts"]
    assert values["net_profit"] == Decimal("-5") and values["parent_holder_net_profit"] == -4
    assert values["financing_cash_flow_net"] is values["exchange_effect"] is None
    assert values["basic_eps"] == Decimal("-0.04") and values["total_debt"] == 1005
    assert result["pdf_sha256"] == sha256(BODY).hexdigest()
    with pytest.raises(src.ArchiveError, match="unreviewed"):
        src.parse_pdf(BODY + b"\n")
    synthetic.pages.pop()
    with pytest.raises(src.ArchiveError, match="extent"):
        src.parse_pdf(BODY)


@pytest.fixture()
def temporary_store(monkeypatch):
    engine = create_engine("duckdb:///:memory:")
    with engine.begin() as conn:
        conn.execute(text("CREATE SCHEMA raw"))
        ImportBatch.__table__.create(conn)
        RawVendorSnapshot.__table__.create(conn)
    names = (src.SYMBOL, *src.SUPPLEMENTS)
    monkeypatch.setattr(store, "control", lambda **_: engine.connect())
    monkeypatch.setattr(store, "duckdb_write_lock", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(store, "path", lambda: Path("unused"))
    monkeypatch.setattr(store, "universe", lambda db: names)
    monkeypatch.setattr(job.annual, "UNIVERSE", store.digest(names))
    try:
        yield engine
    finally:
        engine.dispose()


def test_idempotent_readback_and_bounded_retry(monkeypatch, synthetic, temporary_store):
    assert job.collect()["missing"] == ["page_2", "page_3", "pdf"]
    monkeypatch.setattr(src, "fetch_pdf", lambda: BODY + b"changed")
    partial = job.collect(persist=True)
    assert partial["missing"] == ["pdf"]
    assert partial["errors"][0]["error"].startswith("unreviewed_filing:")
    monkeypatch.setattr(src, "fetch_page", lambda _: pytest.fail("repeated page"))
    monkeypatch.setattr(src, "fetch_pdf", lambda: BODY)
    result = job.collect(persist=True)
    monkeypatch.setattr(src, "fetch_pdf", lambda: pytest.fail("repeated filing"))
    assert result == job.load() == job.collect(persist=True)
    assert result["complete"] and result["receipts"]["pdf"]["rows"] == 1
    assert result["receipts"]["page_2"] == partial["receipts"]["page_2"]
    with temporary_store.begin() as con:
        con.execute(text(
            "UPDATE raw.import_batch SET row_count = 2, accepted_count = 2 "
            "WHERE dataset = :d AND status = 'success'"
        ), {"d": store.UNLISTED_PDF})
    with pytest.raises(ValueError):
        job.load()


def test_no_filing_on_partial_directory(monkeypatch, temporary_store, synthetic):
    monkeypatch.setattr(src, "fetch_page", lambda _: page_json(2))
    monkeypatch.setattr(src, "fetch_pdf", lambda: pytest.fail("unexpected PDF request"))
    result = job.collect(persist=True)
    assert result["missing"] == ["page_3", "pdf"] and result["disclosed"] is None
    assert result["errors"][0]["error"] == "wrong_archive_pagination"
    bad = store.Capture(job.PDF, datetime.now(UTC), "", 0, "transport_error")
    with pytest.raises(ValueError, match="budget"):
        job._budget([(i, bad) for i in range(8)], ["pdf"])


@pytest.mark.parametrize("status,mime,body", [
    (302, "application/json", b"x"), (429, "application/json", b"x"),
    (200, "text/html", b"x"), (200, "application/json", b"x" * 50_001),
    (200, "application/json", b"\xff"),
], ids=["redirect", "rate", "mime", "overflow", "encoding"])
def test_transport_checks(monkeypatch, status, mime, body):
    def stream(method, url, **kw):
        assert method == "GET" and not kw["follow_redirects"]
        assert url.host == "query.sse.com.cn" and url.params["ISZB"] == "0"
        return nullcontext(httpx.Response(
            status, request=httpx.Request(method, url), headers={"Content-Type": mime},
            stream=httpx.ByteStream(body),
        ))

    monkeypatch.setattr(httpx, "stream", stream)
    with pytest.raises(src.ArchiveError):
        src.fetch_page(2)


def summary_envelope(page):
    obj = envelope(page)
    for row in obj["result"]:
        n = int(row["NUM"])
        if n < 67:
            continue
        row["DISCLOSE_DATE"] = "2021-04-30" if n < 137 else "2021-04-17"
        if n in (72, 76):
            suffix = 14 if n == 72 else 18
            title = (
                "东方金钰2020年年度报告摘要" if n == 72 else "东方金钰股份有限公司2020年年度报告"
            )
            code = "600086_20210430"
        elif n in (104, 121):
            suffix = 1 if n == 104 else 4
            title = "宜华生活科技股份有限公司2020年年度报告" + ("正文" if n == 121 else "")
            code = "600978_20210430"
        elif 137 <= n <= 154:
            suffix = sorted(range(1, 19), key=str)[n - 137]
            title, code = "航天通信2020年年报等", "600677_20210417"
        else:
            continue
        row.update(TITLE=title, URL=f"/services/information/delisting/c/{code}_{suffix}.pdf")
    return obj


def summary_page(page):
    return json.dumps(summary_envelope(page), ensure_ascii=False)


def test_summary_directories_and_preserved_original_identity():
    assert {k: q.key for k, q in job.REQUESTS.items()} == {
        "page_2": "f0e343853ac9222fabb039e19399508641975babc09a0ac4d50687702b5e7c4b",
        "page_3": "c92a8696580f1b6dc075a7cc3310e04bce5ee011643ab3903fbdeb61081ddbca",
        "pdf": "e09784452b0dd0cf5e75f4a900ffe2457a0b32c1137476322459e0f6f50d7bb3",
    }
    assert job.SUPPLEMENT_DIRECTORY["page_3"] == job.DIRECTORY["page_3"]
    assert set(job.SUPPLEMENT_DIRECTORY) == {f"page_{i}" for i in range(3, 8)}
    for symbol, expected, target in (
        ("600086.SH", (3, 4), 72), ("600677.SH", (6, 7), 137), ("600978.SH", (5,), 121),
    ):
        pages = {p: summary_page(p) for p in expected}
        proof = src.summary_directory(symbol, pages)
        assert proof["summary_row"] == target
        assert job.SUMMARIES[symbol].params["url"] == proof["url"]
        assert job.SUMMARIES[symbol].params["directory_requests"] == [
            job.SUPPLEMENT_DIRECTORY[f"page_{p}"].key for p in expected
        ]
        pages.pop(expected[-1])
        with pytest.raises(src.ArchiveError):
            src.summary_directory(symbol, pages)
    with pytest.raises(src.ArchiveError):
        src.fetch_summary("600247.SH")
    with pytest.raises(src.ArchiveError):
        src.params(8)


@pytest.mark.parametrize("page,index,key,value", [
    (6, 14, "URL", "/services/information/delisting/c/600677_20210417_19.pdf"),
    (7, 3, "TITLE", "航天通信2020年年度报告"),
    (6, 12, "SECURITY_CODE", "400098"),
    (6, 11, "DISCLOSE_DATE", "2021-04-18"),
    (7, 5, "TITLE", "航天通信2020年年报等"),
])
def test_no_substitution_within_shared_title(page, index, key, value):
    pages = {p: summary_page(p) for p in (6, 7)}
    obj = summary_envelope(page)
    obj["result"][index][key] = value
    pages[page] = json.dumps(obj)
    with pytest.raises(src.ArchiveError):
        src.summary_directory("600677.SH", pages)


def summary_text(symbol):
    ed = src.SUPPLEMENTS[symbol]
    first, second = symbol == "600086.SH", symbol == "600677.SH"
    cover = "公司代码：600086 公司简称：退市金钰" if first else "" if second else "1"
    identity = {
        "600086.SH": "A股 上海证券交易所 退市金钰 600086",
        "600677.SH": "A股 全国中小企业股份转让系统管理的两网和退市公司板块 400098 *ST航通",
        "600978.SH": "公司尚无法追溯重述前期报表",
    }[symbol]
    no, unit = (2 if symbol == "600978.SH" else 3), "单位：元 币种：人民币"
    header = "2020年 2019年 本年比上年 增减(%) 2018年"
    if first:
        header += "\n调整后 调整前 调整后 调整前"
    change = "1.00 2.00 3.00" + (" 4.00 5.00" if first else "")
    peers = "1.00  3.00" if second else change
    adj = "-8.0" if first else "-8.00"
    eps = "-0.0400" if first or second else "-0.04"
    prefix = "1, 234,56 7.89 -12. 34 3,4 56.78" if second else change
    annual = f"""{no}.1 近 3 年的主要会计数据和财务指标
{unit}
{header}
总资产 1,234.00 {prefix}
营业收入 10.00 {change}
归属于上市公
司股东的净利润
-4.00 {peers}
归属于上市公司股东的扣除非经常性损益的净利润 {adj} {peers}
归属于上市公司股东的净资产 -1.00 {peers}
经营活动产生的现金流量净额 -12.00 {change}
基本每股收益（元／股） {eps} {peers}"""
    quarters = f"""{no}.2 报告期分季度的主要会计数据
{unit}
第一季度 （1-3月份） 第二季度 （4-6月份） 第三季度 （7-9月份） 第四季度 （10-12月份）
营业收入 1.00 2.00 3.00 4.00
归属于上市公司股东的净利润
‐1.00 ‐1.00 ‐1.00 ‐ 1.00
归属于上市公司股东的扣除非经常性损益后的净利润 -2.00 -2.00 -2.00 -2.00
经营活动产生的现金流量净额 -3.00 -3.00 -3.00 -3.00"""
    pages = {
        1: cover + ed.issuer + "2020 年年度报告摘要",
        2: f"{ed.auditor}会计师事务所（特殊普通合伙）为本公司出具了{ed.opinion}的审计报告\n"
           + identity,
        ed.table_pages[0]: annual,
    }
    pages[ed.table_pages[-1]] = pages.get(ed.table_pages[-1], "") + "\n" + quarters
    return pages


@pytest.mark.parametrize("symbol", src.SUPPLEMENTS)
def test_summary_amounts_and_conflicts_are_distinct(symbol):
    pages = summary_text(symbol)
    result = src._verify_summary(symbol, pages)
    assert result["amounts"]["assets_total"] == 1234
    assert result["amounts"]["basic_eps"] == Decimal("-0.04")
    assert result["amounts"]["parent_equity"] == -1
    assert "holder_equity_total" not in result["amounts"]
    assert not result["inconsistent_fields"] and len(result["quarter_sum_minus_annual"]) == 4
    assert (symbol == "600978.SH") == result["prior_restatement_unavailable"]
    last = src.SUPPLEMENTS[symbol].table_pages[-1]
    pages[last] = pages[last].replace("‐ 1.00", "‐ 2.01")
    conflict = src._verify_summary(symbol, pages)
    assert conflict["inconsistent_fields"] == ["parent_holder_net_profit"]
    assert conflict["quarter_sum_minus_annual"]["parent_holder_net_profit"] == Decimal("-1.01")
    assert conflict["amounts"]["parent_holder_net_profit"] == -4
    assert not conflict["independent_confirmation"] and not conflict["full_statements"]


@pytest.mark.parametrize("page,old,new", [
    (1, "摘要", ""), (1, "2020", "2019"), (1, "航天", "航宇"), (2, "400098", "600677"),
    (2, "保留意见", "无保留意见"), (5, "单位：元", "单位：万元"), (5, "人民币", "美元"),
    (5, "2020年", "2021年"), (5, "3.2", "3.1"), (5, "10-12月份", "10-11月份"),
    (5, "10.00 ", ""), (5, "-4.00", ""), (5, "‐ 1.00", ""), (5, "-0.0400", "-0.04"),
])
def test_summary_rejects_changed_edition_or_column_shift(page, old, new):
    pages = summary_text("600677.SH")
    pages[page] = pages[page].replace(old, new, 1)
    with pytest.raises(src.ArchiveError):
        src._verify_summary("600677.SH", pages)


@pytest.fixture()
def synthetic_summaries(monkeypatch, synthetic):
    bodies, readers = {}, {BODY: synthetic}
    for symbol, ed in src.SUPPLEMENTS.items():
        body = f"%PDF-1.4\n{symbol}\n%%EOF".encode()
        bodies[symbol] = body
        pages = summary_text(symbol)
        readers[body] = SimpleNamespace(is_encrypted=False, pages=[
            SimpleNamespace(extract_text=lambda p=p, text=pages: text[p])
            for p in range(1, ed.page_count + 1)
        ])
        monkeypatch.setitem(src.SUPPLEMENTS, symbol, replace(
            ed, sha256=sha256(body).hexdigest(), size=len(body),
        ))
    monkeypatch.setattr(src, "PdfReader", lambda stream: readers[stream.read()])
    monkeypatch.setattr(src, "fetch_page", summary_page)
    monkeypatch.setattr(src, "fetch_summary", bodies.__getitem__)
    return bodies


def test_both_cohorts_share_one_page_and_reread_independently(
    monkeypatch, synthetic_summaries, temporary_store,
):
    original = job.collect(persist=True)
    assert original["complete"] and not original["errors"]
    calls = []

    def new_page(p):
        calls.append(p)
        return summary_page(p)

    monkeypatch.setattr(src, "fetch_page", new_page)
    monkeypatch.setattr(src, "fetch_pdf", lambda: pytest.fail("unexpected old filing"))
    assert job.load(supplement=True)["missing"] == [
        "page_4", "page_5", "page_6", "page_7", *src.SUPPLEMENTS,
    ]
    supplement = job.collect(supplement=True, persist=True)
    assert supplement["complete"] and not supplement["errors"]
    assert supplement["receipts"]["page_3"] == original["receipts"]["page_3"]
    assert supplement["scope"] == "raw_only" and supplement["research_only"]
    flags = "strategy_eligible", "pit_verified", "eastmoney_replacement"
    assert not any(supplement[k] for k in flags)
    for symbol, proof in supplement["issuers"].items():
        assert proof["complete"] and proof["pdf_sha256"] == sha256(
            synthetic_summaries[symbol]
        ).hexdigest()
        assert proof["table_pages"] == src.SUPPLEMENTS[symbol].table_pages
        assert proof["document_kind"] == "annual_summary" and not proof["full_statements"]
    monkeypatch.setattr(src, "fetch_summary", lambda _: pytest.fail("repeated summary"))
    assert job.collect(supplement=True, persist=True) == job.load(supplement=True) == supplement
    assert job.collect(persist=True) == original
    assert calls == [4, 5, 6, 7]
    with temporary_store.connect() as conn:
        assert dict(conn.execute(text(
            "SELECT dataset, count(*) FROM raw.vendor_snapshot GROUP BY dataset"
        )).all()) == {store.UNLISTED: 6, store.UNLISTED_PDF: 4}


def test_failed_summary_keeps_only_error_digest_and_retries_within_read_groups(
    monkeypatch, synthetic_summaries, temporary_store,
):
    bodies = synthetic_summaries
    original = job.collect(persist=True)
    for i in range(2):
        wrong = f"%PDF-1.4\nunknown{i}\n%%EOF".encode()
        monkeypatch.setattr(src, "fetch_summary", lambda s, data=wrong: (
            data if s == "600677.SH" else bodies[s]
        ))
        partial = job.collect(supplement=True, persist=True)
        assert partial["missing"] == ["600677.SH", "600978.SH"]
        assert partial["errors"][-1]["error"] == f"unreviewed_summary:{sha256(wrong).hexdigest()}"
        assert job.load() == original
    monkeypatch.setattr(src, "fetch_summary", bodies.__getitem__)
    result = job.collect(supplement=True, persist=True)
    assert result["complete"] and len(result["errors"]) == 2
    assert job.load(supplement=True) == result and job.load() == original
    _, records = job._read()
    pdf = [c for _, c in records if c.request.dataset == store.UNLISTED_PDF]
    assert len(pdf) == 6 > store.PDF_GROUP
    assert all(not c.raw and not c.count for c in pdf if c.error)


def test_summary_needs_its_own_complete_directory(monkeypatch, synthetic_summaries):
    now, symbol = datetime.now(UTC), "600677.SH"
    pages = {3: summary_page(3), 4: summary_page(4), 6: summary_page(6)}
    monkeypatch.setattr(src, "fetch_summary", lambda _: pytest.fail("no directory proof"))
    q = job.SUMMARIES[symbol]
    assert job._capture(q, pages, supplement=True).error == "incomplete_archive"
    records = [
        (p, store.Capture(job.SUPPLEMENT_DIRECTORY[f"page_{p}"], now, raw, 25))
        for p, raw in pages.items()
    ]
    raw = base64.b64encode(synthetic_summaries[symbol]).decode()
    records.append((8, store.Capture(q, now, raw, 1)))
    with pytest.raises(ValueError, match="verified directory"):
        job._verified(records, supplement=True)
    early = datetime(2021, 4, 16, 15, 59, tzinfo=UTC)
    with pytest.raises(ValueError, match="predates"):
        job._verified([(8, store.Capture(q, early, raw, 1))], supplement=True)
    with pytest.raises(src.ArchiveError, match="unreviewed"):
        src.parse_summary(symbol, synthetic_summaries["600978.SH"])


def test_summary_retention_limits_and_preflight():
    assert store._rules(store.UNLISTED)[1:] == (("sse",), 12, 300_000)
    assert store._rules(store.UNLISTED_PDF)[1:] == (("sse",), 8, 10_666_668)
    assert sum(ed.size for ed in src.SUPPLEMENTS.values()) == 972_903
    job._budget([], job._ALL)
    q = job.DIRECTORY["page_2"]
    bad = store.Capture(q, datetime.now(UTC), "", 0, "transport_error")
    with pytest.raises(ValueError, match="budget"):
        job._budget([(i, bad) for i in range(12)], ["page_3"])
    large = replace(bad, raw="z" * src.PAGE_BYTES)
    with pytest.raises(ValueError, match="budget"):
        job._budget([(i, large) for i in range(6)], ["page_3"])
    pdfs = replace(bad, request=job.PDF, raw="A" * 10_500_000)
    with pytest.raises(ValueError, match="budget"):
        job._budget([(1, pdfs)], ["600677.SH"])


def test_reads_cooperate_without_holding_lock_during_download(
    monkeypatch, synthetic_summaries, temporary_store,
):
    held = False
    calls = []

    @contextmanager
    def lock(path, *, timeout_seconds, poll_interval_seconds=None):
        nonlocal held
        assert not held and path == Path("duckdb_write.lock")
        if timeout_seconds == 600:
            assert poll_interval_seconds == 0.1
        calls.append(timeout_seconds)
        held = True
        try:
            yield
        finally:
            held = False

    def page(p):
        assert not held
        return summary_page(p)

    def summary(symbol):
        assert not held
        return synthetic_summaries[symbol]

    monkeypatch.setattr(store, "duckdb_write_lock", lock)
    monkeypatch.setattr(src, "fetch_page", page)
    monkeypatch.setattr(src, "fetch_summary", summary)
    assert job.collect(supplement=True, persist=True)["complete"]
    assert calls[0] == calls[-1] == 600 and calls.count(600) == 2 and not held


def test_crosscheck_preserves_conflicts_and_blocked_tables(synthetic_summaries):
    report = job.collect(supplement=True, preview=True)
    symbol = "600086.SH"
    item = report["issuers"][symbol]
    values = dict(item["amounts"])
    row = dict(
        symbol=symbol, year=2020, diagnostic_only=True, issues=(),
        blocked_tables=(("hithink", "income"), ("eastmoney", "summary")),
        hithink=values, dmsk={}, summary=values, f10={**values, "basic_eps": Decimal("-0.03")},
        states={field: {"same_source": "single"} for field in values},
    )
    row["states"]["assets_total"]["same_source"] = "mismatch"
    item["quarter_sum_minus_annual"]["parent_holder_net_profit"] = Decimal("-1.01")
    refs = {(symbol, 2020): row}
    result = job.crosscheck(report, refs)
    assert result["diagnostic_only"] and not result["independent_confirmation"]
    assert result["issuers"]["600677.SH"]["status"] == "missing_reference"
    checks = result["issuers"][symbol]["channels"]
    assert checks["hithink"]["basic_eps"] == {"status": "blocked_table"}
    assert checks["hithink"]["assets_total"]["status"] == "numeric_match"
    assert checks["summary"]["act_cash_flow_net"] == {"status": "blocked_table"}
    assert checks["dmsk"]["assets_total"] == {"status": "missing"}
    assert checks["f10"]["assets_total"] == {"status": "same_source_conflict"}
    assert checks["f10"]["parent_holder_net_profit"] == {"status": "inconsistent_summary"}
    assert checks["f10"]["basic_eps"] == {
        "status": "numeric_difference", "summary_minus_reference": Decimal("-0.01"),
    }
    row["issues"] = ("issuer_conflict",)
    checks = job.crosscheck(report, refs)["issuers"][symbol]["channels"]
    assert checks["f10"]["basic_eps"] == {"status": "issuer_conflict"}
    assert checks["hithink"]["act_cash_flow_net"]["status"] == "numeric_match"
    row["hithink"] = {"assets_total": 1234.0}
    with pytest.raises(ValueError, match="decimal"):
        job.crosscheck(report, refs)
    row["symbol"] = "600978.SH"
    with pytest.raises(ValueError, match="identity"):
        job.crosscheck(report, refs)
