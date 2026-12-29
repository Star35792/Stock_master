"""In-memory dual-archive and issuer-term checks. No network, files or main database."""

from base64 import b64encode
from dataclasses import replace
from hashlib import sha256

import pytest
from sqlalchemy import select

from scripts.ingest import (
    collect_main_board_rights as original,
    collect_mixed_rights as new,
    mixed_rights_contract as terms,
)
from scripts.research.mixed_declined_rights import Ledger
from tests.test_collect_main_board_rights import count, fake as fake, memory as memory


def document(issue, doc):
    def day(d):
        return f"{d.year}年{d.month}月{d.day}日"

    record, ex = day(issue.record), day(issue.result.published)
    start, end, clear = (day(issue.suspended[i]) for i in (0, 4, 5))
    sz = issue.symbol.endswith(".SZ")
    tag, city = ("R", "深圳") if sz else ("T", "上海")
    text = (
        f"证券代码:{issue.symbol[:6]}证券简称:{issue.name}公告编号:{doc.code}|"
        f"股权登记日{record}({tag}日){city}证券交易所|"
        f"每10股配售{(issue.ratio*10).normalize()}股|{issue.base:,}股为基数|{issue.offered:,}股|"
    )
    if issue.symbol == "601555.SH":
        text += "3,880,518,908股扣除公司回购专用账户所持股份41,701,514股后的股本3,838,817,394股|"
    if doc == issue.offer:
        return (
            text + f"配股发行公告|{tag}-2日{day(doc.published)}|{tag}日{record}|"
            f"配股价格为{issue.price:.2f}元/股|逾期未缴款者视为自动放弃配股认购权|"
            f"{tag}+1日至{tag}+5日{start}至{end}配股缴款起止日期|"
            f"{start}({tag}+1日)至{clear}({tag}+6日)|全天停牌|"
            f"{tag}+6日{clear}登记公司网上清算|{tag}+7日{ex}|发行成功的除权基准日"
        )
    text += (
        f"配股发行结果公告|每股人民币{issue.price:.2f}元|"
        f"认购缴款结束日({end},{tag}+5日)|有效认购数量为{issue.subscribed:,}股|"
        f"认购金额为人民币{issue.price*issue.subscribed:,.2f}元|刊登当日({ex},{tag}+7日)|"
        f"本次配股发行成功。|发行成功的除权基准日|"
        f"自{ex}{'起' if issue.symbol == '601555.SH' else '开市起'}复牌"
    )
    if sz:
        text += "|除权价格依据实际配股比例计算,实际配股比例相当于每10股配售1.413122股"
    return text


def add_market(db, x):
    db.add(original.Security(
        symbol=x.symbol, raw_symbol=x.symbol[:6], name=x.name, exchange=x.symbol[-2:],
        currency="CNY", security_type="stock", list_date=x.listed, source_name="hithink_finance",
    ))
    db.add(original.CorporateAction(
        id=x.action_id, symbol=x.symbol, ex_date=x.result.published, action_type="rights_issue",
        cash_dividend=0, bonus_share_ratio=0, rights_issue_ratio=x.ratio,
        rights_issue_price=x.price, source_name="hithink_finance_dump",
    ))
    for exchange, day, opened, source in x.calendar:
        db.add(original.TradingCalendar(
            trade_date=day, exchange=exchange, is_open=opened, source_name=source,
        ))
    for s, day, status, source, kind, batch in x.statuses:
        db.add(original.SecurityStatusEvent(
            symbol=s, trade_date=day, status=status, source_name=source, source_type=kind,
            batch_id=batch,
        ))


@pytest.fixture
def both(memory, fake, monkeypatch):
    db, calls = memory
    files, texts = fake
    issues, hashes = [], []
    with db.begin():
        for x in terms.ISSUES:
            add_market(db, x)
            docs = []
            for doc in (x.offer, x.result):
                data = files[doc.url] = b"%PDF-followup-"+doc.number.encode()
                texts[data] = document(x, doc)
                h = sha256(data).hexdigest()
                payload = dict(
                    symbol=x.symbol, start=str(doc.published), end=str(doc.published),
                    endpoint=doc.url, rows=[dict(
                        pdf_base64=b64encode(data).decode(), bytes=len(data), pdf_sha256=h,
                    )],
                )
                hashes.append(original.digest(payload))
                docs.append(replace(
                    doc, size=len(data), pages=1, pdf_sha256=h, packet_sha256=hashes[-1],
                ))
            issues.append(replace(x, offer=docs[0], result=docs[1]))
    monkeypatch.setattr(new, "ARCHIVE", replace(
        new.ARCHIVE, issues=tuple(issues), source_hash=original.digest(hashes),
    ))
    return db, calls


def test_frozen_archive_size_market_keys_and_old_observation_identity():
    assert not original.ACTIONS.keys() & new.ACTIONS.keys()
    assert [x.action_id for x in terms.ISSUES] == [36225, 36176, 36197]
    assert sum(doc.size for _, doc in original._documents(new.ARCHIVE)) == 4_077_694
    assert len({doc.url for _, doc in original._documents(new.ARCHIVE)}) == 6
    assert all(len(x.suspended) == 6 and x.subscribed < x.offered for x in terms.ISSUES)
    # Computed on 0a0faad before the archive parameter was introduced.
    stamp = "2026-12-28T00:00:00+00:00"
    receipts = tuple(
        original.Receipt(n.number, i, i+50, n.packet_sha256, n.pdf_sha256, stamp, stamp, stamp)
        for i, (_, n) in enumerate(original._documents(), 1)
    )
    old = original._market(receipts, {x.key: original._control_hash(x) for x in original.ISSUES})
    assert original.digest([p.sha256 for p in old.values()]) == (
        "9d02ea5091c02f083e3d4c3b9318a09b9e419ec336cf345a332ec77b24a58988"
    )


def test_both_sets_are_independent_and_never_implicitly_expand_old_ledger(both, monkeypatch):
    db, calls = both
    assert new.collect()["status"] == "dry_run" and calls == []
    original.collect(persist=True)
    first = original.load_rights()
    with pytest.raises(ValueError, match="missing"):
        new.load_rights()
    report = new.collect(persist=True)
    assert report["status"] == "stored"
    monkeypatch.setattr(original, "_body", lambda *a, **k: pytest.fail("unexpected download"))
    assert new.collect(persist=True) == {**report, "status": "reused"}
    second = new.load_rights()
    assert first == original.load_rights() and calls.count("write") == 2
    assert second.keys() == new.ACTIONS.keys()
    for p in second.values():
        new.validate(p)
        assert p.action == new.ACTIONS[p.symbol, p.ex_date]
        with pytest.raises(ValueError):
            original.validate(p)
    with pytest.raises(ValueError):
        new.validate(next(iter(first.values())))
    Ledger(first)
    for invalid in (second, first | second):
        with pytest.raises(ValueError):
            Ledger(invalid)
    assert count(db, original.ImportBatch) == count(db, original.RawVendorSnapshot) == 12
    assert count(db, original.CorporateAction) == 6
    assert count(db, original.SecurityStatusEvent) == 48


@pytest.mark.parametrize("field", ["record", "issuer", "price"])
def test_market_drift_blocks_before_capture(both, monkeypatch, field):
    db, calls = both
    x = terms.ISSUES[-1]
    with db.begin():
        if field == "record":
            s = original.SecurityStatusEvent
            row = db.scalar(select(s).where(s.symbol == x.symbol, s.trade_date == x.record))
            row.batch_id += 1
        elif field == "issuer":
            issuer = original.Security
            db.scalar(select(issuer).where(issuer.symbol == x.symbol)).exchange = "SH"
        else:
            db.get(original.CorporateAction, x.action_id).rights_issue_price += 1
    monkeypatch.setattr(original, "_body", lambda *a, **k: pytest.fail("unexpected download"))
    with pytest.raises(ValueError, match="changed identity"):
        new.collect(persist=True)
    assert calls == ["read"] and count(db, original.ImportBatch) == 0


def test_failed_new_projection_rolls_back_only_new_set(both, monkeypatch):
    db, calls = both
    original.collect(persist=True)
    before = original.load_rights()
    with monkeypatch.context() as patch:
        def reject(*args):
            raise ValueError("projection failed")

        patch.setattr(original, "_market", reject)
        with pytest.raises(ValueError, match="projection failed"):
            new.collect(persist=True)
    assert calls[-2:] == ["write", "unlock"] and before == original.load_rights()
    assert count(db, original.RawVendorSnapshot) == count(db, original.ImportBatch) == 6


def test_renamed_set_cannot_escape_duplicate_or_corruption_check(both, monkeypatch):
    db, calls = both
    new.collect(persist=True)
    with db.begin():
        for model in (original.RawVendorSnapshot, original.ImportBatch):
            for row in db.scalars(select(model)):
                row.dataset = "unrelated"
                row.source_name = "unexpected"
    monkeypatch.setattr(original, "_body", lambda *a, **k: pytest.fail("unexpected download"))
    with pytest.raises(ValueError, match="partial"):
        new.collect(persist=True)
    assert calls.count("write") == 1


@pytest.mark.parametrize(("which", "offer", "invalid"), [
    (0, True, "自动放弃"), (0, True, "2022年4月11日"), (0, False, "1,054,713,257"),
    (1, True, "41,701,514"), (1, True, "7.19"), (1, False, "3,838,817,394"),
    (1, False, "8,103,013,112.17"), (1, False, "2021年12月23日"),
    (2, True, "R+6日"), (2, True, "深圳证券交易所"), (2, True, "每10股配售1.5股"),
    (2, False, "1.413122"), (2, False, "150,525,773"), (2, False, "复牌"),
])
def test_contract_rejects_changed_notice(which, offer, invalid):
    x = terms.ISSUES[which]
    n = x.offer if offer else x.result
    text = document(x, n)
    terms.check_text(x, n, text)
    with pytest.raises(ValueError):
        terms.check_text(x, n, text.replace(invalid, "unknown"))


def test_new_collection_requires_explicit_storage(monkeypatch):
    monkeypatch.setattr(new, "collect", lambda **kw: pytest.fail("unexpected collection"))
    with pytest.raises(SystemExit):
        new.main(["--st"])
