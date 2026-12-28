"""No network, files or persistent control connection in this suite."""

from dataclasses import FrozenInstanceError, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from app.models import ImportBatch, RawVendorSnapshot, TradingCalendar
from scripts.ingest import (
    collect_industry_etfs as cli,
    industry_etf_contract as contract,
    industry_etf_evidence as evidence,
    industry_etf_market as market,
    industry_etf_review as review,
    industry_etf_sources as sources,
)

DAY = date(2024, 8, 12)
SYMBOL = "512200.SH"
ROW = [str(DAY), "1.02", "1.05", "1", "1.024", "1000", "1022"]


def packets(*, peer=None):
    return {
        source: sources.capture(SYMBOL, source, "https://example.test", {}, [row])
        for source, row in (
            (sources.SSE, ROW), (sources.SINA, ROW if peer is None else peer),
            (sources.NOTICES, ["document"]),
        )
    }


def test_frozen_source_counts_and_calendar():
    assert len(set(contract.SYMBOLS)) == len(contract.LISTINGS) == 12
    assert set(contract.SYMBOLS) == set(contract.LISTINGS)
    assert len(contract.PDF_SHA256) == 39 and sources.COUNT == 75
    assert sum(map(len, contract.CHANGES.values())) == sum(map(len, contract.CASH.values())) == 9
    assert sum(bool(row[2]) for group in contract.CHANGES.values() for row in group) == 3
    with pytest.raises(ValueError, match="calendar"):
        contract.check_days(tuple(contract.START+timedelta(days=i) for i in range(1635)))


@pytest.mark.parametrize("position,value", [
    (0, "2024-08-13"), (1, "1.021"), (2, "1.06"), (3, "0.999"), (4, "1.023"),
    (5, "1001"), (6, "1021"), (5, "0"), (6, "NaN"), (4, "1.0241"), (1, "1.06"),
])
def test_each_peer_field_is_required(position, value):
    changed = ROW.copy()
    changed[position] = value
    with pytest.raises(ValueError):
        review.prices(SYMBOL, packets(peer=changed), [DAY], set())


def test_suspension_cannot_hide_duplicates_or_close_gaps():
    previous = DAY - timedelta(days=3)
    group = packets()
    accepted = review.prices(SYMBOL, group, [previous, DAY], {previous})
    assert accepted[sources.SSE] == accepted[sources.SINA]
    assert accepted[sources.SSE][0] is not accepted[sources.SINA][0]
    for suspended in (set(), {DAY}, {previous, DAY}):
        with pytest.raises(ValueError):
            review.prices(SYMBOL, group, [previous, DAY], suspended)
    group[sources.SSE].payload["rows"].append(ROW)
    with pytest.raises(ValueError, match="duplicate"):
        review.prices(SYMBOL, group, [DAY], set())


@pytest.mark.parametrize("symbol,price,volume,amount", [
    ("512480.SH", "0.873", "985732669", "860544620"),
    ("512880.SH", "1.218", "1496078629", "1822223770"),
])
def test_whole_yuan_rounding_only_for_two_reviewed_exceptions(symbol, price, volume, amount):
    flat = date(2024, 10, 8)
    group = packets()
    for p in group.values():
        p.payload["rows"] = [[str(flat), *[price]*4, volume, amount]]
    rows = review.prices(symbol, group, [flat], set())
    assert rows[sources.SSE][0].amount == Decimal(amount)
    with pytest.raises(ValueError, match="turnover"):
        review.prices(SYMBOL, group, [flat], set())
    for p in group.values():
        p.payload["rows"][0][-1] = str(int(amount)-1)
    with pytest.raises(ValueError, match="turnover"):
        review.prices(symbol, group, [flat], set())


def test_sse_listing_identity():
    paragraph = (
        "交易型开放式指数证券投资基金基金简称南方中证全指房地产ETF基金代码512200"
        "上市交易所上海证券交易所上市日期2017年9月25日基金类型股票型交易币种人民币"
    )
    assert review._listing(SYMBOL, paragraph)[0] == date(2017, 9, 25)
    for old, new in (("人民币", "美元"), ("股票型", "债券型"), ("2017", "2024"), ("5122", "5120")):
        with pytest.raises(ValueError, match="listing"):
            review._listing(SYMBOL, paragraph.replace(old, new))


def test_share_change_dates_and_ceiling_need_two_documents():
    record = date(2024, 8, 9)
    text_ = "512200合并比例为0.35806260权益登记日2024年8月9日上进位"
    plan = text_+"除权日:2024年8月12日"
    outcome = text_+"合并结果"
    terms, = contract.CHANGES[SYMBOL]
    assert review._change(SYMBOL, terms, plan, outcome, [record, DAY]) is None
    for part in ["上进位", "512200", "0.35806260", "合并结果"]:
        with pytest.raises(ValueError):
            review._change(SYMBOL, terms, plan, outcome.replace(part, ""), [record, DAY])


def test_share_change_requires_explicit_halt_and_resume():
    symbol = "512170.SH"
    terms, = contract.CHANGES[symbol]
    record, halt, ex = [date(2021, 2, d) for d in (23, 24, 25)]
    text_ = "512170权益登记日2021年2月23日1:3"
    plan = text_+"份额拆分日(2021年2月24日)停牌"
    outcome = text_+"拆分结果2021年2月25日起恢复交易"
    days = [record, halt, ex]
    assert review._change(symbol, terms, plan, outcome, days) == halt
    for p, r, sessions in (
        (text_, outcome, days), (plan, text_, days), (plan, outcome, [record, ex]),
    ):
        with pytest.raises(ValueError):
            review._change(symbol, terms, p, r, sessions)


def test_reject_missing_price_response_and_oversized_packets():
    for rows in ([], [["x"]]*3001, [["x"*1_000_000]]):
        with pytest.raises(ValueError):
            sources.capture(SYMBOL, "sse_dayk", "https://example.test", {}, rows)


def test_transport_retries_bounded(monkeypatch):
    attempts = []

    def failed(*args, **kwargs):
        attempts.append(1)
        raise httpx.ConnectError("connection aborted")

    monkeypatch.setattr(sources, "_body", failed)
    monkeypatch.setattr(sources.time, "sleep", lambda _: None)
    with pytest.raises(httpx.ConnectError):
        sources._request("https://example.test")
    assert len(attempts) == 3


@pytest.fixture
def archive(monkeypatch):
    """Same transaction, readback and duplicate checks as the real writer, with three inputs."""
    group = tuple(packets().values())
    monkeypatch.setattr(sources, "SYMBOLS", (SYMBOL,))
    monkeypatch.setattr(sources, "PDF_SHA256", {})
    monkeypatch.setattr(sources, "COUNT", 3)
    monkeypatch.setattr(evidence, "COUNT", 3)
    monkeypatch.setattr(evidence, "SOURCE_HASH", sources.check_scope(group))
    monkeypatch.setattr(evidence, "START", DAY)
    monkeypatch.setattr(evidence, "END", DAY)
    monkeypatch.setattr(evidence, "check_days", lambda days: None)
    engine = create_engine("duckdb:///:memory:")
    try:
        with engine.connect() as conn:
            with conn.begin():
                for schema in ("raw", "market"):
                    conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
                for model in (ImportBatch, RawVendorSnapshot, TradingCalendar):
                    model.__table__.create(conn)
            with Session(bind=conn) as db, db.begin():
                db.add_all(TradingCalendar(
                    exchange=v, trade_date=DAY, is_open=True,
                ) for v in ("SH", "SZ"))
            yield conn, group
    finally:
        engine.dispose()


def test_locked_append_reuse_and_immutable_identity(archive):
    conn, group = archive
    first = evidence.append(conn, group)
    second = evidence.append(conn, [
        replace(p, observed_at=datetime.now(UTC)) for p in group
    ])
    assert first == second and len(first) == 3
    with Session(bind=conn) as db:
        existing, receipts = evidence.read(db)
        assert first == receipts
        assert len(db.scalars(select(RawVendorSnapshot)).all()) == 3
        assert tuple(sorted(group, key=lambda p: p.key)) == existing
    with pytest.raises(ValueError, match="time"):
        evidence.append(conn, [replace(p, observed_at=datetime(2020, 1, 1, tzinfo=UTC))
                               for p in group])


@pytest.mark.parametrize("sql", [
    "UPDATE raw.import_batch SET status='failed'",
    "UPDATE raw.import_batch SET source_type='manual'",
    "UPDATE raw.import_batch SET source_name='changed'",
    "UPDATE raw.import_batch SET batch_no='bad'||id",
    "UPDATE raw.import_batch SET accepted_count=0",
    "UPDATE raw.vendor_snapshot SET snapshot_date='1999-01-01'",
    "UPDATE raw.vendor_snapshot SET row_hash='bad'",
    """UPDATE raw.vendor_snapshot SET raw_payload=
       json_merge_patch(raw_payload,'{"rows":[["different"]]}')""",
    "DELETE FROM raw.vendor_snapshot WHERE id=1",
])
def test_refuse_to_repair_or_hide_tampering(archive, sql):
    conn, group = archive
    evidence.append(conn, group)
    with conn.begin():
        conn.execute(text(sql))
    with pytest.raises(ValueError):
        evidence.append(conn, group)


def test_rollback_on_readback_failure(archive, monkeypatch):
    conn, group = archive
    read = evidence.read

    def damaged(db):
        found, receipts = read(db)
        return found[:1], receipts

    monkeypatch.setattr(evidence, "read", damaged)
    with pytest.raises(ValueError, match="storage"):
        evidence.append(conn, group)
    with Session(bind=conn) as db:
        assert read(db) == ((), ())


def test_cannot_write_on_changed_calendar(archive):
    conn, group = archive
    with conn.begin():
        conn.exec_driver_sql("UPDATE market.trading_calendar SET is_open=false WHERE exchange='SZ'")
    with pytest.raises(ValueError, match="calendars differ"):
        evidence.append(conn, group)


def test_orm_reconciliation_and_fraction_from_market():
    group = packets()
    prices = review.prices(SYMBOL, group, [DAY], set())
    refs = {p.source: evidence.Receipt(
        SYMBOL, p.source, 100+i, 10+i, p.sha256, p.observed_at, p.observed_at,
    ) for i, p in enumerate(group.values())}
    event = contract.Event(
        SYMBOL, date(2024, 8, 6), date(2024, 8, 9), DAY, None, Decimal(),
        Decimal("0.35806260"), "merge", "ceiling", "1"*64, "2"*64,
    )
    with market._memory() as conn, Session(bind=conn, autoflush=False) as db, db.begin():
        db.add(TradingCalendar(exchange="SH", trade_date=DAY, is_open=True))
        listed, actions, halted = market._references(
            db, [DAY], SYMBOL, date(2017, 9, 25), "test", "a"*64, [event], set(),
        )
        assert listed == date(2017, 9, 25) and actions == [event] and not halted
        market._stage(db, SYMBOL, prices, refs)
        db.expunge_all()
        bar, = market._read_prices(db, SYMBOL, prices[sources.SSE], refs)
        assert bar.trade_date == DAY and bar.close == Decimal("1.024")
        with pytest.raises(FrozenInstanceError):
            bar.close = 999
        refs[sources.SINA] = replace(refs[sources.SINA], snapshot_id=99999)
        with pytest.raises(ValueError, match="lineage"):
            market._read_prices(db, SYMBOL, prices[sources.SSE], refs)


def test_offline_load_never_reaches_the_vendor(monkeypatch):
    monkeypatch.setattr(sources, "collect", lambda: pytest.fail("network used"))
    monkeypatch.setattr(evidence, "archive", lambda: ((), (), ()))
    with pytest.raises(ValueError, match="scope"):
        cli.load_market()


def test_utc_receipt_identity_does_not_depend_on_connection_timezone(archive):
    conn, group = archive
    with conn.begin():
        conn.exec_driver_sql("SET TimeZone='Pacific/Honolulu'")
    saved = evidence.append(conn, group)
    with conn.begin():
        conn.exec_driver_sql("SET TimeZone='Asia/Shanghai'")
    with Session(bind=conn) as db:
        _, loaded = evidence.read(db)
        assert saved == loaded
        assert all(r.finished_at.tzinfo is UTC for r in loaded)


def test_reject_second_snapshot_even_in_another_dataset(archive):
    conn, group = archive
    refs = evidence.append(conn, group)
    with Session(bind=conn) as db, db.begin():
        db.add(RawVendorSnapshot(
            batch_id=refs[0].batch_id, dataset="other", source_name="other",
            snapshot_date=DAY, raw_payload={}, row_hash="a"*64,
        ))
    with pytest.raises(ValueError, match="duplicated"):
        evidence.append(conn, group)
