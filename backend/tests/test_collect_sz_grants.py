"""Synthetic bytes and isolated DuckDB only. No network or real account data."""

from base64 import b64encode
from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from decimal import Decimal as D, localcontext
from hashlib import sha256
from types import SimpleNamespace as Row

import pytest
from sqlalchemy import func, select

from scripts.ingest import collect_sz_grants as c, sz_grant_contract as contract
from scripts.research.sz_grant_bounds import bounds


def text(x):
    def day(d):
        return f"{d.year}年{d.month}月{d.day}日"

    record, ex = day(x.record), day(x.ex)
    return (
        f"证券代码:{x.symbol[:6]}证券简称:{x.name}公告编号:{x.doc.code}二、本次实施|"
        f"以公司现有总股本{x.base:,}股为基数,向全体股东每10股派{x.cash*10:.6f}元人民币现金(含税|"
        f"以资本公积金向全体股东每10股转增{x.ratio*10:.6f}股|"
        f"待个人转让股票时,根据其持股期限计算应纳税额|分红后总股本增至{x.base+x.added:,}股|"
        f"股权登记日为:{record},除权除息日为:{ex}|截止{record}下午深圳证券交易所收市后|"
        f"股于{ex}直接记入股东证券账户|不足1股的部分,按小数点后尾数由大到小排序依次向股东派发1股"
        "(若尾数相同时则在尾数相同者中由系统随机排序派发)|"
        f"委托中国结算深圳分公司代派的A股股东现金红利将于{ex}通过股东托管证券公司|"
        f"无限售条件流通股的起始交易日为{ex}|{x.unrestricted:,}|"
        f"{x.added:,}{x.base+x.added:,}|董事会{day(x.doc.published)}"
    )


@pytest.fixture
def fake(monkeypatch):
    issues, files, documents = [], {}, {}
    for x in c.ISSUES:
        n = x.doc
        body = files[n.url] = b"%PDF-test"+n.number.encode()
        documents[body] = text(x)
        pdf_hash = sha256(body).hexdigest()
        payload = dict(
            symbol=x.symbol, start=str(n.published), end=str(n.published), endpoint=n.url,
            rows=[dict(pdf_base64=b64encode(body).decode(), bytes=len(body), pdf_sha256=pdf_hash)],
        )
        issues.append(replace(x, doc=replace(
            n, size=len(body), pages=1, pdf_sha256=pdf_hash, packet_sha256=c.digest(payload),
        )))

    def parse(stream, *, strict):
        assert strict
        value = documents[stream.read()]
        return Row(is_encrypted=False, pages=[Row(extract_text=lambda: value)])

    def fetch(url, *, byte_limit):
        assert byte_limit == len(files[url])
        return files[url]

    monkeypatch.setattr(c, "ISSUES", tuple(issues))
    monkeypatch.setattr(c, "SOURCE_HASH", c.digest([x.doc.packet_sha256 for x in issues]))
    monkeypatch.setattr(c, "_body", fetch)
    monkeypatch.setattr(contract, "PdfReader", parse)
    return files, documents


def seed(db):
    for x in c.ISSUES:
        db.add(c.Security(
            symbol=x.symbol, raw_symbol=x.symbol[:6], name=x.name, exchange="SZ", currency="CNY",
            security_type="stock", list_date=x.listed, source_name="hithink_finance",
        ))
        db.add(c.CorporateAction(
            id=x.action_id, symbol=x.symbol, ex_date=x.ex, action_type="mixed",
            cash_dividend=x.vendor_cash, bonus_share_ratio=x.ratio, rights_issue_ratio=D(),
            rights_issue_price=D(), source_name="hithink_finance_dump",
        ))
        for exchange, d, opened, source in x.calendar:
            db.add(c.TradingCalendar(
                trade_date=d, exchange=exchange, is_open=opened, source_name=source,
            ))
        for s, d, status, source, kind, batch in x.statuses:
            db.add(c.SecurityStatusEvent(
                symbol=s, trade_date=d, status=status, source_name=source,
                source_type=kind, batch_id=batch,
            ))


@pytest.fixture
def memory(fake, monkeypatch):
    calls = []
    with c._memory(
        c.ImportBatch, c.RawVendorSnapshot, c.TradingCalendar,
        c.Security, c.SecurityStatusEvent, c.CorporateAction,
    ) as db:
        with db.begin():
            seed(db)

        @contextmanager
        def session(*, write=False):
            if write:
                assert calls[-1] == "lock"
            calls.append("write" if write else "read")
            with db.begin():
                yield db

        @contextmanager
        def lock(*, timeout_seconds):
            assert timeout_seconds == 10 and not db.in_transaction()
            calls.append("lock")
            try:
                yield
            finally:
                calls.append("unlock")

        monkeypatch.setattr(c, "_control", session)
        monkeypatch.setattr(c, "duckdb_write_lock", lock)
        yield db, calls


def count(db, model):
    return db.scalar(select(func.count()).select_from(model))


def test_fixed_contract_and_rejection_of_other_versions():
    assert c.SOURCE_HASH == c.digest([x.doc.packet_sha256 for x in c.ISSUES])
    assert sum(x.doc.size for x in c.ISSUES) == 231319
    assert [x.action_id for x in c.ISSUES] == [43501, 56527]
    for x in c.ISSUES:
        contract.check_text(x, text(x))
        assert x.cash != x.vendor_cash and x.cash.quantize(D(".000001")) == x.vendor_cash
        with pytest.raises(ValueError):
            c.packet(x, x.doc, b"%PDF-other")
        with pytest.raises(ValueError, match="invalid archived"):
            c.verify(x, {"rows": [{"pdf_base64": "broken"}]})


@pytest.mark.parametrize("field", [
    "证券代码", "股权登记日", "除权除息日", "以资本公积金", "随机排序", "由大到小",
    "直接记入", "代派", "起始交易日", "董事会", "现金", "转增", "二、本次实施",
])
def test_distinguish_final_terms_from_proposal(field):
    for x in c.ISSUES:
        with pytest.raises(ValueError, match="distribution terms"):
            contract.check_text(x, text(x).replace(field, "wrong"))


def test_default_and_loader_are_disjoint(memory, monkeypatch):
    db, calls = memory
    assert c.collect()["market_verified"] is False and calls == []
    monkeypatch.setattr(c, "_capture", lambda: pytest.fail("unexpected download"))
    with pytest.raises(ValueError, match="missing verified"):
        c.load_grants()
    with pytest.raises(ValueError, match="explicit"):
        c.collect(persist=1)
    assert calls == ["read"] and count(db, c.ImportBatch) == 0


def test_storage_readback_and_reuse_without_network(memory, monkeypatch):
    db, calls = memory
    report = c.collect(persist=True)
    assert calls == ["read", "lock", "write", "read", "unlock"]
    assert report["status"] == "stored"
    monkeypatch.setattr(c, "_body", lambda *a, **kw: pytest.fail("unexpected network call"))
    assert c.collect(persist=True) == {**report, "status": "reused"}
    proofs = c.load_grants()
    assert calls.count("write") == 1
    assert count(db, c.ImportBatch) == count(db, c.RawVendorSnapshot) == 2
    assert count(db, c.CorporateAction) == 2
    for x in c.ISSUES:
        proof = proofs[x.key]
        c.validate(proof)
        assert proof.disclosed == x.doc.published < proof.record_date == x.record
        assert proof.ex_date == proof.listed_date == proof.payment_date == x.ex
        assert proof.transfer_ratio == x.ratio and proof.cash_per_share == x.cash
        assert proof.research_only and not proof.pit_verified and proof.action == x.action
        assert len(proof.sha256) == 64 and proof.receipt.pdf_sha256 == x.doc.pdf_sha256


@pytest.mark.parametrize("target", ["identity", "status", "calendar", "cash", "date", "extra"])
def test_market_control_drift_blocks_before_download(memory, monkeypatch, target):
    db, calls = memory
    with db.begin():
        if target == "identity":
            db.scalar(select(c.Security)).list_date = date(2000, 1, 1)
        elif target == "status":
            db.scalar(select(c.SecurityStatusEvent)).batch_id = 0
        elif target == "calendar":
            db.scalar(select(c.TradingCalendar)).is_open = False
        elif target == "date":
            db.scalar(select(c.CorporateAction)).record_date = c.ISSUES[0].record
        elif target == "cash":
            db.scalar(select(c.CorporateAction)).cash_dividend = D(".60")
        else:
            x = c.ISSUES[0]
            db.add(c.CorporateAction(
                symbol=x.symbol, ex_date=x.record, action_type="cash_dividend",
                cash_dividend=D(1), source_name="unconfirmed",
            ))
    monkeypatch.setattr(c, "_capture", lambda: pytest.fail("source controls must be first"))
    with pytest.raises(ValueError, match="changed identity"):
        c.collect(persist=True)
    assert calls == ["read"] and count(db, c.RawVendorSnapshot) == 0


@pytest.mark.parametrize("target", ["body", "hash", "time", "params", "status", "count", "extra"])
def test_corrupt_or_incomplete_receipts_never_repaired_in_place(memory, target):
    db, calls = memory
    c.collect(persist=True)
    with db.begin():
        r = db.scalar(select(c.RawVendorSnapshot))
        b = db.get(c.ImportBatch, r.batch_id)
        if target == "body":
            r.raw_payload = {**r.raw_payload, "rows": []}
        elif target == "hash":
            r.row_hash = "0"*64
        elif target == "time":
            r.snapshot_date = date(1990, 1, 1)
        elif target == "params":
            b.request_params = {**b.request_params, "endpoint": "elsewhere"}
        elif target == "count":
            b.row_count = 2
        elif target == "status":
            b.status = "failed"
        else:
            db.add(c.RawVendorSnapshot(
                batch_id=b.id, source_name="foreign", dataset="foreign",
                row_hash="f"*64, snapshot_date=r.snapshot_date, raw_payload={},
            ))
    with pytest.raises(ValueError):
        c.load_grants()
    with pytest.raises(ValueError):
        c.collect(persist=True)
    assert calls.count("write") == 1


def test_parallel_importer_can_finish_between_preflight_and_lock(memory, monkeypatch):
    db, calls = memory
    download = c._capture

    def acquire():
        packets = download()
        with db.begin():
            _, reused = c._append(db, packets)
            assert not reused
        return packets

    monkeypatch.setattr(c, "_capture", acquire)
    assert c.collect(persist=True)["status"] == "reused"
    assert calls == ["read", "lock", "write", "read", "unlock"]
    assert count(db, c.ImportBatch) == count(db, c.RawVendorSnapshot) == 2


def test_partial_flag_and_bad_last_document_cannot_start_a_write(memory, fake):
    db, calls = memory
    with pytest.raises(SystemExit):
        c.main(["--st"])
    files, documents = fake
    documents[files[c.ISSUES[-1].doc.url]] = "proposal only"
    with pytest.raises(ValueError, match="distribution terms"):
        c.collect(persist=True)
    assert calls == ["read"] and count(db, c.ImportBatch) == 0


def test_second_insert_exception_cannot_leave_the_first_behind(memory, monkeypatch):
    db, calls = memory
    store = c.store

    def fail_last(target, *args, **kwargs):
        if target is db and kwargs["symbol"] == c.ISSUES[-1].symbol:
            assert count(db, c.ImportBatch) == 1
            raise ValueError("second insert failed")
        return store(target, *args, **kwargs)

    monkeypatch.setattr(c, "store", fail_last)
    with pytest.raises(ValueError, match="second insert"):
        c.collect(persist=True)
    assert calls == ["read", "lock", "write", "unlock"]
    assert count(db, c.ImportBatch) == count(db, c.RawVendorSnapshot) == 0


def test_postcommit_read_failure_can_be_checked_without_a_second_write(memory, monkeypatch):
    db, calls = memory
    with monkeypatch.context() as patch:
        patch.setattr(c, "load_grants", lambda: {})
        with pytest.raises(ValueError, match="after commit"):
            c.collect(persist=True)
    assert calls == ["read", "lock", "write", "unlock"]
    monkeypatch.setattr(c, "_capture", lambda: pytest.fail("unnecessary refetch"))
    assert c.collect(persist=True)["status"] == "reused"
    assert len(c.load_grants()) == 2 and calls.count("write") == 1
    assert count(db, c.ImportBatch) == count(db, c.RawVendorSnapshot) == 2


def test_failed_market_projection_rolls_back_both_raw_inserts(memory, monkeypatch):
    db, calls = memory

    def reject(*args):
        raise ValueError("market drift")

    monkeypatch.setattr(c, "_market", reject)
    with pytest.raises(ValueError, match="market drift"):
        c.collect(persist=True)
    assert calls[-1] == "unlock"
    assert count(db, c.RawVendorSnapshot) == count(db, c.ImportBatch) == 0


def test_input_packets_order_and_size(memory, monkeypatch):
    db, _ = memory
    packets = c._capture()
    for values in ((), packets[:1], packets[::-1], packets+packets):
        with db.begin(), pytest.raises(ValueError, match="unexpected grant packet"):
            c._append(db, values)
    monkeypatch.setattr(c, "MAX_BYTES", 1)
    with pytest.raises(ValueError, match="unexpected grant packet"):
        c.collect(persist=True)
    assert count(db, c.ImportBatch) == 0


def test_boundaries_at_verified_holdings_and_separate_cash_rounding(memory):
    c.collect(persist=True)
    proofs = list(c.load_grants().values())
    values = (
        (0, 100, "29.9914900", "59.98", "59.98"),
        (0, 200, "59.9829800", "119.96", "119.97"),
        (0, 300, "89.9744700", "179.94", "179.95"),
        (0, 400, "119.9659600", "239.93", "239.93"),
        (1, 100, "19.8511100", "19.85", "19.85"),
    )
    for i, n, extra, cash, old in values:
        proof = proofs[i]
        with localcontext(prec=6):
            r = bounds(proof, n)
        assert bounds(proof, n) == r
        assert r.theoretical == D(extra) and r.basis == proof.cash_per_share*n
        assert (r.floor, r.ceil) == (int(D(extra)), int(D(extra))+1)
        assert r.gross == D(cash) and r.old_gross == D(old) and r.cash_delta == D(cash)-D(old)
        assert len(r.sha256) == 64 and r.proof_sha256 == proof.sha256
        assert not r.individual_credit_verified and r.research_only
    # Per-shareholder truncation applies once, not to every acquisition lot.
    assert 5*bounds(proofs[1], 200).gross != bounds(proofs[1], 1000).gross


def test_quantity_contract_and_projection_tamper(memory):
    c.collect(persist=True)
    for x, proof in zip(c.ISSUES, c.load_grants().values(), strict=True):
        for n in (0, -100, False, 1.5, D(100), x.base, x.unrestricted+1):
            with pytest.raises(ValueError, match="record-date"):
                bounds(proof, n)
        assert bounds(proof, x.unrestricted).ceil <= x.added
        exact = bounds(proof, 10_000_000)
        assert exact.floor == exact.ceil == exact.theoretical
        for bad in (
            replace(proof, cash_per_share=x.vendor_cash),
            replace(proof, transfer_ratio=D(1)),
            replace(proof, receipt=replace(proof.receipt, snapshot_id=0)),
            replace(proof, sha256="invalid"), replace(proof, pit_verified=True),
            replace(proof, listed_date=proof.record_date),
            replace(proof, action=()), replace(proof, unrestricted=x.base),
        ):
            with pytest.raises(ValueError):
                bounds(bad, 100)
