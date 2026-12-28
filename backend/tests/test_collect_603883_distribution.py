"""Hermetic 603883 raw, market and account controls. No live files or database."""

import json
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal as D
from hashlib import sha256
from types import SimpleNamespace
from weakref import ref

import pytest
from sqlalchemy import func, select

from scripts.ingest import collect_603883_distribution as issuer
from scripts.research import mixed_stock_actions as stocks
from tests.test_mixed_stock_actions import EX, UNKNOWN, WINDOW, X, market, settle

ROW = "A股2024/6/26-2024/6/272024/6/272024/6/27"
SAMPLE = (
    "证券代码:603883证券简称:老百姓公告编号:2024-039|2023年年度权益分派实施公告|"
    "2024年6月13日的2023年年度股东大会|差异化分红送转:否|"
    "A股每股现金红利0.66元|基础分红每股派发0.50元|特别分红每股派发0.16元|"
    "共每股派发0.66元|一并发放|以资本公积金|股东每股转增0.30股|"
    "584,793,211股为基数|385,963,519.26元|转增175,437,963股|760,231,174股|"
    "暂不扣缴所得税,实际派发现金红利为每股0.66元|待实际转让股票时|"
    "实际税负为20%|实际税负为10%|" + ROW + "|" + ROW + "|董事会2024年6月21日"
)


@pytest.fixture
def pdf(monkeypatch):
    from base64 import b64encode

    body = b"%PDF-artificial"
    hash_ = sha256(body).hexdigest()
    payload = dict(
        symbol=X, start="2024-06-21", end="2024-06-21", endpoint=issuer.URL,
        rows=[dict(pdf_base64=b64encode(body).decode(), bytes=len(body), pdf_sha256=hash_)],
    )
    monkeypatch.setattr(issuer, "PDF_BYTES", len(body))
    monkeypatch.setattr(issuer, "PDF_HASH", hash_)
    monkeypatch.setattr(issuer, "PACKET_HASH", issuer.digest(payload))
    monkeypatch.setattr(issuer, "_body", lambda url, *, byte_limit: body)
    monkeypatch.setattr(issuer, "issuer_text", lambda data: SAMPLE)
    return payload


@pytest.fixture
def memory(pdf, monkeypatch):
    calls = []
    with issuer._memory(
        issuer.ImportBatch, issuer.RawVendorSnapshot, issuer.Security, issuer.TradingCalendar,
        issuer.CorporateAction,
    ) as db:
        with db.begin():
            db.add(issuer.Security(
                symbol=X, raw_symbol="603883", exchange="SH", currency="CNY", name="old name",
                security_type="stock", list_date=date(2015, 4, 23), source_name="hithink_finance",
            ))
            for venue, day, opened, source in issuer.SESSIONS:
                db.add(issuer.TradingCalendar(
                    exchange=venue, trade_date=day, is_open=opened, source_name=source,
                ))
            for row in issuer.OVERLAP:
                db.add(issuer.CorporateAction(
                    id=row[0], symbol=X, ex_date=EX, action_type=row[3], cash_dividend=row[4],
                    bonus_share_ratio=row[5], rights_issue_ratio=D(), rights_issue_price=D(),
                    source_name=issuer.VENDOR,
                ))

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

        monkeypatch.setattr(issuer, "_control", control)
        monkeypatch.setattr(issuer, "duckdb_write_lock", lock)
        yield db, calls


def test_default_is_memory_only_and_offline_read_never_collects(memory):
    db, calls = memory
    report = issuer.collect()
    assert report["status"] == "dry_run" and not report["market_verified"] and not calls
    with pytest.raises(ValueError, match="missing verified"):
        issuer.load_distribution()
    assert calls == ["read"]
    assert db.scalar(select(func.count()).select_from(issuer.ImportBatch)) == 0


def test_append_after_lock_only_then_reuse_without_fetching(memory, monkeypatch):
    db, calls = memory
    first = issuer.collect(persist=True)
    assert calls == ["read", "lock", "write", "read", "unlock"]
    monkeypatch.setattr(issuer, "_body", lambda *_a, **_k: pytest.fail("unexpected network"))
    again = issuer.collect(persist=True)
    assert again == {**first, "status": "reused"} and calls.count("write") == 1
    proof = issuer.load_distribution()
    issuer.validate(proof)
    assert proof.research_only and not proof.pit_verified
    assert proof.disclosed == date(2024, 6, 21) and proof.record_date == date(2024, 6, 26)
    assert proof.ex_date == proof.payment_date == proof.listed_date == EX
    assert proof.cash_per_share == D(".66") and proof.transfer_ratio == D(".30")
    assert proof.receipt.sha256 == issuer.PACKET_HASH
    assert db.scalar(select(func.count()).select_from(issuer.ImportBatch)) == 1
    assert db.scalar(select(func.count()).select_from(issuer.RawVendorSnapshot)) == 1
    assert db.scalar(select(func.count()).select_from(issuer.CorporateAction)) == 2
    assert issuer._controls(db) == proof.controls_sha256


@pytest.mark.parametrize("defect", [
    "identity", "calendar", "market", "metadata", "orphan", "extra", "hash",
])
def test_control_or_receipt_drift_never_causes_repair_or_refetch(memory, defect, monkeypatch):
    db, calls = memory
    issuer.collect(persist=True)
    with db.begin():
        row = db.scalar(select(issuer.RawVendorSnapshot))
        if defect == "identity":
            db.scalar(select(issuer.Security)).currency = "USD"
        elif defect == "calendar":
            db.scalar(select(issuer.TradingCalendar)).is_open = False
        elif defect == "market":
            db.get(issuer.CorporateAction, 46143).transfer_share_ratio = D(".30")
        elif defect == "metadata":
            db.scalar(select(issuer.ImportBatch)).request_params = {}
        elif defect == "orphan":
            db.delete(row)
        elif defect == "extra":
            db.add(issuer.RawVendorSnapshot(
                batch_id=row.batch_id, source_name=row.source_name, dataset="misrouted",
                snapshot_date=row.snapshot_date, raw_payload={"changed": True}, row_hash="f"*64,
            ))
        else:
            row.row_hash = "0"*64
    monkeypatch.setattr(issuer, "_body", lambda *_a, **_k: pytest.fail("must not repair"))
    with pytest.raises(ValueError):
        issuer.collect(persist=True)
    assert calls.count("write") == 1


def test_post_append_validation_error_rolls_back_both_raw_rows(memory, pdf, monkeypatch):
    db, _ = memory
    monkeypatch.setattr(issuer, "issuer_text", lambda body: "invalid")
    with pytest.raises(ValueError, match="distribution terms"), db.begin():
        issuer._append(db, pdf, datetime.now(UTC))
    for table in (issuer.ImportBatch, issuer.RawVendorSnapshot):
        assert db.scalar(select(func.count()).select_from(table)) == 0


@pytest.mark.parametrize("field", [
    "2024-039", "2024/6/26", "2024/6/27", "0.66", "0.50", "0.16", "0.30",
    "一并发放", "以资本公积金", "20%", "10%", "385,963,519.26", "董事会2024年6月21日",
])
def test_both_date_tables_terms_and_tax_text_are_verified_independently(pdf, monkeypatch, field):
    monkeypatch.setattr(issuer, "issuer_text", lambda body: SAMPLE.replace(field, "bad", 1))
    with pytest.raises(ValueError, match="distribution terms"):
        issuer._check_pdf(pdf)


def test_tampered_bytes_and_unreviewed_mode_are_rejected(pdf):
    with pytest.raises(ValueError, match="PDF bytes"):
        issuer._payload(b"%PDF-artificiaX")
    with pytest.raises(ValueError):
        issuer._check_pdf({**pdf, "rows": [{"pdf_base64": "?"}]})
    with pytest.raises(ValueError):
        issuer.collect(persist=1)


def market_inputs():
    source = market({EX: {X: UNKNOWN}}, days=WINDOW, symbols=(X,))
    con = SimpleNamespace(execute=lambda *_: SimpleNamespace(fetchall=lambda: issuer.OVERLAP))
    return con, source


@pytest.mark.parametrize("supplemental", [False, True])
def test_actual_record_and_payment_credited_once_without_stock_table_rewrite(memory, supplemental):
    issuer.collect(persist=True)
    proof = issuer.load_distribution()
    con, source = market_inputs()
    inputs, receipt = stocks.prepare(con, source, [EX], proof)
    assert receipt["overlap"]["market_sha256"] == proof.sha256
    assert receipt["overlap"]["resolved"] and inputs is not source and ref(inputs)() is inputs
    assert source.events[EX][X] == UNKNOWN
    book, holdings = stocks.Ledger(supplemental=supplemental), {}
    settle(book, holdings, WINDOW[0], source, buys={X: 100})
    assert book.open(EX, holdings, inputs, None) == frozenset({X})
    assert holdings == {X: 130} and not book.receivable
    assert book.close(EX, holdings, {}, {}) == 66
    assert book.tax.lots[X][0].rights[0].record_date == proof.record_date
    assert not book.tax.lots[X][1].rights
    assert settle(book, holdings, WINDOW[2], source, sells={X: 130})[1] == D("-13.20")
    report = book.summary()
    assert report["tax"]["dividends"] == 1 and not report["tax"]["proxy_dividends"]
    assert report["net_cash"] == D("52.80") and report["grant_events"] == 1
    json.dumps(receipt, default=str)


def test_changed_proof_or_missing_previous_close_blocks(memory):
    issuer.collect(persist=True)
    proof = issuer.load_distribution()
    con, source = market_inputs()
    for changed in (
        replace(proof, payment_date=WINDOW[2]), replace(proof, cash_per_share=D(".5")),
        replace(proof, controls_sha256="unknown"), replace(proof, sha256="bad"),
        replace(proof, receipt=replace(proof.receipt, snapshot_id=777)),
    ):
        with pytest.raises(ValueError):
            stocks.prepare(con, source, [EX], changed)
    inputs, _ = stocks.prepare(con, source, [EX], proof)
    book, holdings = stocks.Ledger(), {}
    settle(book, holdings, date(2024, 6, 25), source, buys={X: 100})
    with pytest.raises(stocks.UnsettledStockAction, match="record balance"):
        book.open(EX, holdings, inputs, None)
    del source.quotes[X, WINDOW[0]]
    with pytest.raises(ValueError, match="chronology"):
        stocks.prepare(con, source, [EX], proof)
