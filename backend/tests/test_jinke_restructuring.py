"""Synthetic terms and receipts only. Never contact an exchange or open a database."""

import base64
import json
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256

import pytest

from app.data_sources import issuer_filing as pdf, jinke_restructuring as source
from scripts.ingest import annual_evidence as store, collect_jinke_restructuring as job

PLAN = b"%PDF-1.7 fake plan %%EOF"
RESUME = b"%PDF-1.7 fake resumption %%EOF"
NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _notice(role):
    plan = role == "plan"
    e = source.EDITIONS[role]
    title = source.EDITIONS["plan"].title
    p = ["正文"] * (e.pages + 1)
    p[1] = f"{source.ISSUER}{e.title}证券简称：*ST 金科 证券代码：000656 公告编号：{e.number}号"
    p[-1] = source.ISSUER + "董事会" + e.signed
    p[3] = (
        "已回购股份数量1,000股后的9,000股为基数，按照每10股转增10股的比例，"
        "实施资本公积转增股本，预计转增9,000股。转增后公司总股本将增加至19,000股。"
        "前述转增股票不向原股东分配，全部由管理人按照重整计划的规定进行分配和处置。"
    )
    p[4] = "转增股票中的4,000股用于引入重整投资人。转增股票中的5,000股用于偿付债务。"
    p[5] = (
        "原总股本数为10,000股，由重整投资人受让的转增股份数为4,000股，"
        "抵偿公司重整债务的转增股份数为5,000股，向原股东分配导致流通股增加数为0股。"
        "转增股份支付给上市公司的对价为4,000.00元。抵偿债务的金额为25,700.00元。"
        "=(4,000.00元+25,700.00元)/(4,000股+5,000股+0股)=3.30元/股。"
    )
    name = "" if plan else "金科股份"
    p[6] = (
        f"低于或等于本次重整{name}资本公积转增股本的平均价3.30元/股，"
        "公司股权登记日次一交易日的股票开盘参考价无需调整。"
    )
    account = f"管理人开立的{source.ISSUER}破产企业财产处置专用账户"
    prior = "股权登记日前一交易日(2025年9月10日)公司股票收盘价"
    if plan:
        p[2] = (
            "股权登记日为2025年9月11日，转增股本上市日为2025年9月12日。"
            "拟向深圳证券交易所申请2025年9月11日公司股票停牌1个交易日，并于2025年9月12日复牌。"
        )
        p[4] += "一般公式（前收盘价-现金红利）。重整投资人受让转增股份支付的现金。"
        p[6] += f"本次资本公积转增股本将直接登记至{account}。"
    else:
        p[1] += (
            f"公司于2025年9月9日披露了《{title}》，本次重整资本公积转增股本的平均价为3.30元/股。"
            f"{prior}1.45元/股，首个交易日开盘的股票开盘参考价无需调整。"
            "转增的9,000股股份已全部登记至"
        )
        p[2] = (
            f"{account}。至此，公司总股本将增至19,000股。"
            "股权登记日(2025年9月11日)开市起停牌1个交易日，公司股票将于(2025年9月12日)"
            f"开市起复牌，转增股本上市日为2025年9月12日。《{title}》(公告编号:2025-108号)"
        )
        p[5] = p[5].replace("支付给上市公司的对价", "支付的现金")
        p[6] += (
            f"{prior}1.45元/股，截至2025年9月11日，公司为执行《重整计划》转增的9,000股股份"
            "已全部完成转增，公司总股本增至19,000股。上述9,000股股份已全部登记至公司"
        )
        p[7] = (
            f"{account}，后续将由法院根据申请另行划转至金科股份的债权人和重整投资人证券账户。"
            f"股权登记日(2025年9月11日)公司股票停牌，股权登记日公司股票收盘价为{prior}，"
            "即1.45元/股，该收盘价小于本次资本公积转增股本的平均价格3.30元/股，"
            "公司股权登记日次一交易日(2025年9月12)的股票开盘参考价无需调整。"
            "证券代码:000656)将于2025年9月12日(星期五)开市起复牌。"
        )
    return p


@pytest.fixture
def pages(monkeypatch):
    texts = {PLAN: _notice("plan"), RESUME: _notice("resumption")}
    for role, body in zip(source.EDITIONS, texts, strict=True):
        old = source.EDITIONS[role]
        monkeypatch.setitem(source.EDITIONS, role, replace(old, digest=sha256(body).hexdigest()))
    monkeypatch.setattr(
        source.annual_report_text, "extract", lambda b: "\f".join(texts[b][1:]),
    )
    return texts


def test_two_scopes_and_unadjusted_reference(pages):
    terms = source.verify(PLAN, RESUME)
    plan, outcome = terms["plan"], terms["execution"]
    assert plan["suspension_requested_sessions"] == 1
    assert "record_suspended" not in plan and "prior_close" not in plan
    assert plan["original_holder_new_shares"] == outcome["original_holder_new_shares"] == 0
    assert outcome["manager_registered_shares"] == 9000
    assert outcome["investor_shares"] == 4000 and outcome["creditor_shares"] == 5000
    assert outcome["average_price"] == "3.30"
    assert outcome["prior_close"] == outcome["reference_price"] == "1.45"
    assert outcome["reference_adjusted"] is False and outcome["actual_open"] is None
    assert outcome["holder_cash_per_share"] is None and outcome["holder_tax_per_share"] is None
    assert outcome["cash_distribution_declared"] is False and outcome["record_suspended"]
    assert outcome["pages"]["allocation"] == [3, 4, 5]
    assert outcome["resume_date"] == plan["listing_date"] == "2025-09-12"


@pytest.mark.parametrize(("body", "page", "old", "new"), [
    (PLAN, 1, "000656", "000650"),
    (RESUME, 1, "2025-110", "2025-109"),
    (PLAN, 1, "集团股份", "投资股份"),
    (PLAN, 9, "八日", "九日"),
    (PLAN, 2, "11日", "12日"),
    (PLAN, 3, "不向原股东", "向原股东"),
    (PLAN, 3, "10股转增10股", "10股转增1股"),
    (PLAN, 4, "4,000股", "4,100股"),
    (PLAN, 4, "5,000股", "4,000股"),
    (RESUME, 5, "增加数为0股", "增加数为1,000股"),
    (RESUME, 5, "增加数为0股", "增加数为10股"),
    (RESUME, 5, "5,000股+0股", "4,000股+0股"),
    (RESUME, 5, "25,700.00", "25,800.00"),
    (RESUME, 5, "3.30", "3.31"),
    (PLAN, 6, "无需调整", "需要调整"),
    (PLAN, 6, "管理人", "股东"),
    (PLAN, 7, "正文", "向股东派现每10股1元"),
    (RESUME, 4, "偿付债务", "偿付债务。含税"),
    (RESUME, 2, "停牌1个", "停牌2个"),
    (RESUME, 2, "2025-108", "2025-109"),
    (RESUME, 2, "上市日为2025年9月12日", "上市日为2025年9月15日"),
    (RESUME, 2, "19,000股", "18,000股"),
    (RESUME, 6, "上述9,000股", "上述6,000股"),
    (RESUME, 7, "债权人和重整投资人", "原股东"),
    (RESUME, 7, "2025年9月10日", "2025年9月8日"),
    (RESUME, 7, "1.45元", "1.35元"),
    (RESUME, 7, "无需调整", "需调整"),
    (RESUME, 7, "星期五", "星期四"),
])
def test_reject_ambiguous_or_contradictory_notice(pages, body, page, old, new):
    assert old in pages[body][page]
    pages[body][page] = pages[body][page].replace(old, new)
    with pytest.raises(pdf.FilingError):
        source.verify(PLAN, RESUME)


def test_reject_other_edition_before_extraction(monkeypatch):
    monkeypatch.setattr(source.annual_report_text, "extract", lambda _: pytest.fail("extraction"))
    with pytest.raises(pdf.FilingError, match="unverified_edition"):
        source.verify(RESUME, PLAN)
    with pytest.raises(pdf.FilingError, match="unexpected_notice"):
        source.fetch("https://example.invalid/")


@pytest.fixture
def receipts(monkeypatch, pages):
    data = {}
    names = (source.SYMBOL,)
    monkeypatch.setattr(job.archive, "UNIVERSE", store.digest(names))
    monkeypatch.setattr(job, "_read", lambda: (names, data))
    monkeypatch.setattr(job, "sleep", lambda _: None)
    monkeypatch.setattr(job.archive, "_save", lambda *_: pytest.fail("write"))
    monkeypatch.setattr(pdf, "fetch", lambda *_: pytest.fail("network"))
    return data


def test_read_only_and_refusal_stops_new_requests(monkeypatch, receipts):
    assert job.collect()["proof"] is None
    calls = []

    def refuse(provider, url):
        calls.append((provider, url))
        raise pdf.FilingError("http_error", status=403)

    def save(group, _):
        assert len(group) == 1
        receipts[1] = group[0]

    monkeypatch.setattr(pdf, "fetch", refuse)
    monkeypatch.setattr(job.archive, "_save", save)
    assert job.collect(persist=True)["failures"][1]["reason"] == "http_403"
    with pytest.raises(ValueError, match="refused"):
        job.collect(persist=True)
    assert calls == [("szse", source.EDITIONS["plan"].url)]


def test_one_pair_only_with_historical_failure(monkeypatch, receipts):
    first = job._requests()["plan"]
    failed = replace(first, source="cninfo", params=dict(
        first.params, url="https://static.cninfo.com.cn/finalpage/2025-09-09/1224645547.PDF",
    ))
    receipts[1] = store.Capture(failed, NOW, "", 0, "http_555")
    bodies = {"plan": PLAN, "resumption": RESUME}
    files = {source.EDITIONS[r].url: body for r, body in bodies.items()}
    calls = []

    def fetch(provider, url):
        calls.append(provider)
        return files.pop(url)

    def save(group, _):
        assert len(group) == 2
        editions = {}
        for i, c in enumerate(group, start=2):
            receipts[i] = c
            role = c.request.params["role"]
            editions[role] = dict(
                **c.request.params, batch=i, source="szse", received=c.observed.isoformat(),
                pdf_sha256=sha256(bodies[role]).hexdigest(), pdf_bytes=len(bodies[role]),
            )
        monkeypatch.setattr(job, "PROOF_SHA256", store.digest(job._proof(editions, bodies)))

    monkeypatch.setattr(pdf, "fetch", fetch)
    monkeypatch.setattr(job.archive, "_save", save)
    report = job.collect(persist=True)
    assert job.collect(persist=True) == job.load() == report
    assert report["complete"] and report["failures"][1]["source"] == "cninfo"
    assert calls == ["szse", "szse"] and not files
    proof = json.loads(json.dumps(report["proof"]))
    assert job.validate(proof) is None
    for key, value in (
        ("batch", 1), ("pdf_sha256", "0" * 64), ("announced", "2025-09-10"),
        ("record_date", "2025-09-12"), ("reference_price", Decimal("1.45")),
        ("original_holder_new_shares", False), ("holder_tax_per_share", "0"),
    ):
        with pytest.raises(ValueError):
            job.validate(dict(proof, execution=dict(proof["execution"], **{key: value})))


def test_reject_foreign_duplicate_and_early_receipts(receipts):
    first = job._requests()["plan"]
    c = store.Capture(first, NOW, base64.b64encode(PLAN).decode("ascii"), 1)
    receipts[1] = replace(c, observed=datetime(2025, 9, 8, tzinfo=UTC))
    with pytest.raises(ValueError, match="before published"):
        job.load()
    receipts[1] = replace(c, request=replace(first, source="cninfo"))
    with pytest.raises(ValueError, match="unrecognized"):
        job.load()
    receipts[1] = replace(c, raw=base64.b64encode(RESUME).decode("ascii"))
    with pytest.raises(ValueError, match="unreviewed"):
        job.collect(persist=True)
    receipts[1] = receipts[2] = c
    with pytest.raises(ValueError, match="competing"):
        job.load()
