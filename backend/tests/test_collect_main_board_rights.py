"""Synthetic rights documents, isolated ORM tables, and no external services."""

from base64 import b64encode
from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from hashlib import sha256
from types import SimpleNamespace as Row

import pytest
from sqlalchemy import func, select

from scripts.ingest import collect_main_board_rights as c, main_board_rights_contract as terms


def document(issue, notice):
    def day(d):
        return f"{d.year}年{d.month}月{d.day}日"

    record, ex = day(issue.record), day(issue.result.published)
    first, last, clear = (day(issue.suspended[i]) for i in (0, 4, 5))
    common = (
        f"证券代码:{issue.symbol[:6]}证券简称:{issue.name}公告编号:{notice.code}|"
        f"每10股配售{(issue.ratio*10).normalize()}股|{issue.base:,}股|{issue.offered:,}股|"
    )
    if notice == issue.offer:
        return (
            common + f"配股发行公告|T-2日{day(issue.offer.published)}|"
            f"配股价格为{issue.price:.2f}元/股|T日{record}|"
            f"T+1日至T+5日{first}至{last}|{first}(T+1日)至{clear}(T+6日)|"
            f"全天停牌T+6日{clear}登记公司网上清算T+7日{ex}|发行成功的除权基准日|"
            "逾期未缴款者视为自动放弃配股认购权"
        )
    return (
        common + f"配股发行结果公告|{record}|每股人民币{issue.price:.2f}元|"
        f"认购缴款结束日({last},T+5日)|配股有效认购数量为{issue.subscribed:,}股|"
        f"认购金额为人民币{issue.price*issue.subscribed:,.2f}元|刊登当日({ex},T+7日)|"
        f"配股发行成功。|发行成功的除权基准日|自{ex}起复牌"
    )


@pytest.fixture
def fake(monkeypatch):
    files, texts = {}, {}
    issues, hashes = [], []
    for issue in terms.ISSUES:
        docs = []
        for doc in (issue.offer, issue.result):
            data = files[doc.url] = b"%PDF-synthetic-"+doc.number.encode()
            texts[data] = document(issue, doc)
            pdf_hash = sha256(data).hexdigest()
            payload = dict(
                symbol=issue.symbol, start=str(doc.published), end=str(doc.published),
                endpoint=doc.url, rows=[dict(
                    pdf_base64=b64encode(data).decode(), bytes=len(data), pdf_sha256=pdf_hash,
                )],
            )
            hashes.append(c.digest(payload))
            docs.append(replace(
                doc, size=len(data), pages=1, pdf_sha256=pdf_hash, packet_sha256=hashes[-1],
            ))
        issues.append(replace(issue, offer=docs[0], result=docs[1]))

    def fetch(url, *, byte_limit):
        assert len(files[url]) == byte_limit
        return files[url]

    def parse(stream, *, strict):
        assert strict
        body = stream.read()
        return Row(is_encrypted=False, pages=[Row(extract_text=lambda: texts[body])])

    monkeypatch.setattr(c, "ISSUES", tuple(issues))
    monkeypatch.setattr(c, "SOURCE_HASH", c.digest(hashes))
    monkeypatch.setattr(c, "_body", fetch)
    monkeypatch.setattr(terms, "PdfReader", parse)
    return files, texts


def seed(db):
    for x in c.ISSUES:
        db.add(c.Security(
            symbol=x.symbol, raw_symbol=x.symbol[:6], name=x.name, exchange="SH", currency="CNY",
            security_type="stock", list_date=x.listed, source_name="hithink_finance",
        ))
        db.add(c.CorporateAction(
            id=x.action_id, symbol=x.symbol, ex_date=x.result.published, action_type="rights_issue",
            cash_dividend=D(0), bonus_share_ratio=D(0), rights_issue_ratio=x.ratio,
            rights_issue_price=x.price, source_name="hithink_finance_dump",
        ))
        for venue, d, opened, source in x.calendar:
            db.add(c.TradingCalendar(
                trade_date=d, exchange=venue, is_open=opened, source_name=source,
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
        c.ImportBatch, c.RawVendorSnapshot, c.CorporateAction, c.TradingCalendar,
        c.Security, c.SecurityStatusEvent,
    ) as db:
        with db.begin():
            seed(db)

        @contextmanager
        def control(*, write=False):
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

        monkeypatch.setattr(c, "_control", control)
        monkeypatch.setattr(c, "duckdb_write_lock", lock)
        yield db, calls


def count(db, model):
    return db.scalar(select(func.count()).select_from(model))


def test_exact_contract_bound_and_real_market_keys():
    assert c.SOURCE_HASH == c.digest([n.packet_sha256 for _, n in c._documents()])
    assert sum(n.size for _, n in c._documents()) == 6_333_374
    assert len({n.url for _, n in c._documents()}) == 6
    assert [r[0] for r in c.ACTIONS.values()] == [36195, 42096, 35414]
    assert all(len(r) == 14 and r[3] == "rights_issue" for r in c.ACTIONS.values())
    for issue in c.ISSUES:
        assert len(issue.suspended) == 6
        assert list(issue.suspended) == sorted(set(issue.suspended))
        assert issue.offer.published < issue.record < issue.suspended[0]
        assert issue.suspended[-1] < issue.result.published


def test_dry_run_and_offline_read_are_disjoint(memory):
    db, calls = memory
    report = c.collect()
    assert report["status"] == "dry_run" and not report["market_verified"] and not calls
    with pytest.raises(ValueError, match="missing verified"):
        c.load_rights()
    assert calls == ["read"] and count(db, c.RawVendorSnapshot) == 0
    with pytest.raises(ValueError, match="explicit"):
        c.collect(persist=1)


def test_atomic_storage_market_readback_and_reuse(memory, monkeypatch):
    db, calls = memory
    capture = c._capture

    def download():
        assert not db.in_transaction() and calls == ["read"]
        return capture()

    monkeypatch.setattr(c, "_capture", download)
    first = c.collect(persist=True)
    assert calls == ["read", "lock", "write", "read", "unlock"]
    assert first["status"] == "stored"
    assert c.collect(persist=True) == {**first, "status": "reused"}
    assert calls.count("write") == 1
    observations = c.load_rights()
    assert observations.keys() == c.ACTIONS.keys()
    for issue in c.ISSUES:
        proof = observations[issue.key]
        c.validate(proof)
        assert proof.action == issue.action and proof.ratio == issue.ratio
        assert proof.price == issue.price and proof.disclosed == issue.offer.published
        assert proof.record_date == issue.record and proof.ex_date == issue.result.published
        assert proof.payment_start == issue.suspended[0]
        assert proof.payment_end == issue.suspended[4]
        assert proof.clearing_date == issue.suspended[5]
        assert proof.suspended_days == issue.suspended
        assert proof.research_only and not proof.pit_verified
        assert len(proof.receipts) == 2 and len(proof.sha256) == 64
    assert count(db, c.ImportBatch) == count(db, c.RawVendorSnapshot) == 6
    assert count(db, c.CorporateAction) == 3 and count(db, c.SecurityStatusEvent) == 24


@pytest.mark.parametrize("bad", ["identity", "calendar", "status", "batch", "terms", "extra"])
def test_preflight_block_before_network_or_writes(memory, monkeypatch, bad):
    db, calls = memory
    with db.begin():
        if bad == "identity":
            db.scalar(select(c.Security)).currency = "USD"
        elif bad == "calendar":
            db.scalar(select(c.TradingCalendar)).is_open = False
        elif bad == "status":
            db.scalar(select(c.SecurityStatusEvent).where(
                c.SecurityStatusEvent.status == "suspended",
            )).status = "normal"
        elif bad == "batch":
            db.scalar(select(c.SecurityStatusEvent)).batch_id = -1
        elif bad == "terms":
            db.get(c.CorporateAction, 36195).rights_issue_price = D("14.44")
        else:
            db.add(c.CorporateAction(
                symbol="600030.SH", ex_date=date(2022, 1, 27), action_type="cash_dividend",
                cash_dividend=D(1), source_name="extra",
            ))
    monkeypatch.setattr(c, "_capture", lambda: pytest.fail("unexpected network"))
    with pytest.raises(ValueError, match="changed identity"):
        c.collect(persist=True)
    assert calls == ["read"] and count(db, c.ImportBatch) == 0


@pytest.mark.parametrize("bad", ["source", "timestamp", "type", "params", "status", "counts",
                                 "orphan", "extra", "bytes", "hash", "duplicate"])
def test_corrupt_archive_is_never_repaired_by_refetch(memory, monkeypatch, bad):
    db, calls = memory
    c.collect(persist=True)
    with db.begin():
        row = db.scalar(select(c.RawVendorSnapshot))
        batch = db.get(c.ImportBatch, row.batch_id)
        if bad == "source":
            row.source_name = "other"
        elif bad == "timestamp":
            row.snapshot_date = date(2020, 1, 1)
        elif bad == "type":
            batch.source_type = "file"
        elif bad == "params":
            batch.request_params = {**batch.request_params, "scope": "publish"}
        elif bad == "status":
            batch.status = "failed"
        elif bad == "counts":
            batch.accepted_count = 0
        elif bad == "orphan":
            db.delete(row)
        elif bad in ("extra", "duplicate"):
            db.add(c.RawVendorSnapshot(
                batch_id=row.batch_id, source_name=c.SOURCE,
                dataset="wrong" if bad == "extra" else c.RAW, row_hash=row.row_hash,
                snapshot_date=row.snapshot_date, raw_payload=row.raw_payload,
            ))
        elif bad == "bytes":
            row.raw_payload = {**row.raw_payload, "rows": [{"pdf_base64": "AA=="}]}
        else:
            row.row_hash = "a"*64
    monkeypatch.setattr(c, "_capture", lambda: pytest.fail("unexpected repair"))
    with pytest.raises(ValueError):
        c.collect(persist=True)
    assert calls.count("write") == 1


def test_archive_reconciles_a_writer_who_finished_during_acquisition(memory, monkeypatch):
    db, calls = memory
    capture = c._capture

    def race():
        packets = capture()
        with db.begin():
            c._append(db, packets)
        return packets

    monkeypatch.setattr(c, "_capture", race)
    assert c.collect(persist=True)["status"] == "reused"
    assert calls == ["read", "lock", "write", "read", "unlock"]
    assert count(db, c.ImportBatch) == count(db, c.RawVendorSnapshot) == 6


def test_rollback_all_six_on_last_market_check(memory, monkeypatch):
    db, calls = memory

    def reject(*args):
        raise ValueError("invalid market projection")

    monkeypatch.setattr(c, "_market", reject)
    with pytest.raises(ValueError, match="projection"):
        c.collect(persist=True)
    assert calls == ["read", "lock", "write", "unlock"]
    assert count(db, c.ImportBatch) == count(db, c.RawVendorSnapshot) == 0


def test_modified_proof_or_out_of_order_receipts_are_rejected(memory):
    c.collect(persist=True)
    proof = next(iter(c.load_rights().values()))
    for changed in (
        replace(proof, price=D("14.44")), replace(proof, ratio=D(".14")),
        replace(proof, suspended_days=proof.suspended_days[:-1]),
        replace(proof, ex_date=proof.clearing_date), replace(proof, controls_sha256="bad"),
        replace(proof, receipts=tuple(reversed(proof.receipts))), replace(proof, action=()),
        replace(proof, receipts=(replace(proof.receipts[0], batch_id=91919), proof.receipts[1])),
    ):
        with pytest.raises(ValueError):
            c.validate(changed)


def test_short_flag_cannot_arm_real_storage(monkeypatch):
    monkeypatch.setattr(c, "collect", lambda **kw: pytest.fail("unexpected storage"))
    with pytest.raises(SystemExit) as err:
        c.main(["--st"])
    assert err.value.code == 2


@pytest.mark.parametrize("word", [
    "2022年1月14日", "2022年1月18日", "14.43", "每10股配售1.5股", "自动放弃", "全天停牌",
    "2022年1月19日", "2022年1月25日", "2022年1月26日", "2022年1月27日", "登记公司网上清算",
])
def test_offer_requires_the_whole_subscription_and_halt_schedule(word):
    x = c.ISSUES[0]
    text = document(x, x.offer)
    terms.check_text(x, x.offer, text)
    with pytest.raises(ValueError):
        terms.check_text(x, x.offer, text.replace(word, "changed"))


@pytest.mark.parametrize("word", [
    "发行成功。", "发行成功的除权基准日", "复牌", "2022年1月27日", "2022年1月25日",
    "1,552,021,645", "22,395,672,337.35", "10,648,448,329", "1,597,267,249",
])
def test_result_requires_actual_subscription_distinct_from_offered_shares(word):
    x = c.ISSUES[0]
    text = document(x, x.result)
    terms.check_text(x, x.result, text)
    with pytest.raises(ValueError):
        terms.check_text(x, x.result, text.replace(word, "changed"))


def test_bad_last_pdf_text_or_size_prevents_persistent_transaction(memory, fake):
    db, calls = memory
    files, texts = fake
    last = c.ISSUES[-1].result
    texts[files[last.url]] = "unexpected"
    with pytest.raises(ValueError, match="resumption"):
        c.collect(persist=True)
    with pytest.raises(ValueError, match="unreviewed rights issue PDF"):
        terms.packet(c.ISSUES[-1], last, files[last.url]+b"!")
    assert calls == ["read"] and count(db, c.ImportBatch) == 0


def test_error_after_commit_preserves_single_copy_and_can_be_rechecked(memory, monkeypatch):
    db, calls = memory
    with monkeypatch.context() as patch:
        patch.setattr(c, "load_rights", lambda: {})
        with pytest.raises(ValueError, match="after commit"):
            c.collect(persist=True)
    monkeypatch.setattr(c, "_capture", lambda: pytest.fail("unnecessary refetch"))
    assert c.collect(persist=True)["status"] == "reused"
    assert len(c.load_rights()) == 3 and calls.count("write") == 1
    assert count(db, c.RawVendorSnapshot) == count(db, c.ImportBatch) == 6
