from contextlib import nullcontext
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session

from app.data_sources import SecurityRecord, TradingDayRecord
from app.database import session as app_session
from app.database.base import Base
from app.models.market import CorporateAction, DailyBar, DailyBarSourceCompare
from app.models.raw import RawDailyBar, RawVendorSnapshot
from app.repositories.market import (
    DailyBarRepository,
    SecurityRepository,
    TradingCalendarRepository,
)
from scripts.ingest import (
    advance_510300_research_market as ingest,
    review_510300_cash_distribution as distribution,
)
from scripts.research import observe_etf_trend as observation

DAY = date(2024, 10, 9)
BASE_DAY = date(2024, 10, 8)
SINA = {
    "date": f"{DAY}T00:00:00.000Z", "open": 4.014, "high": 4.035,
    "low": 3.97, "close": 4.018, "volume": 4541716993, "amount": 18175530912,
}
TENCENT = [str(DAY), "4.014", "4.018", "4.035", "3.970", "45417170.000"]
NOTICE_PATH = "/disclosure/fund/announcement/c/new/2024-10-09/510300_20241009_TEST.pdf"
TEST_PDF = b"%PDF-1.4 test distribution"


def distribution_evidence(ex, monkeypatch):
    record, pay = ex - timedelta(days=1), ex + timedelta(days=1)
    issuer_days = [f"{day.year}年{day.month}月{day.day}日" for day in (DAY, record, ex, pay)]
    monkeypatch.setattr(distribution, "issuer_text", lambda _body: (
        f"基金主代码510300 公告送出日期：{issuer_days[0]} 权益登记日{issuer_days[1]} "
        f"除息日{issuer_days[2]} 现金红利发放日{issuer_days[3]} "
        "本次分红方案（单位：元/10 份基金份额） 1.2300"
    ))
    manifest = distribution.manifest_values({
        "notice_path": NOTICE_PATH, "pdf_sha256": sha256(TEST_PDF).hexdigest(),
        "announced_date": str(DAY), "record_date": str(record),
        "ex_date": str(ex), "payment_date": str(pay), "cash_per_share": "0.123",
    })
    return distribution.evidence(
        manifest, [{"URL": NOTICE_PATH, "SSEDATE": str(DAY), "TITLE": "基金分红公告"}],
        [{"FUNDCODE": "510300", "ID": "test", "PUBLISHDATEDesc": str(DAY)}],
        [{"权益登记日": str(record), "除息日": str(ex), "分红发放日": str(pay),
          "每10份分红": "每10份派现金1.2300元"}], TEST_PDF,
    )


@pytest.fixture
def memory_market(monkeypatch):
    engine = create_engine("duckdb:///:memory:")
    try:
        with engine.begin() as db:
            for schema in app_session.SCHEMAS:
                db.execute(text(f"CREATE SCHEMA {schema}"))
        Base.metadata.create_all(engine)
        with Session(engine) as db:
            SecurityRepository().upsert_many(db, records=[
                SecurityRecord(ingest.SYMBOL, ingest.SYMBOL, "ETF", "etf", "SH", "CNY", BASE_DAY),
            ], source_name="sse_reference")
            TradingCalendarRepository().upsert_many(db, records=[
                TradingDayRecord("SH", BASE_DAY), TradingDayRecord("SH", DAY),
            ], source_name="test_calendar")
            db.add(DailyBar(
                symbol=ingest.SYMBOL, trade_date=BASE_DAY, adjust_type="none", security_type="etf",
                open=Decimal(4), high=Decimal(4), low=Decimal(4), close=Decimal(4),
                source_name="frozen", source_count=1, quality_status="trusted", is_suspect=False,
            ))
            db.commit()
        monkeypatch.setattr(app_session, "SessionLocal", lambda: Session(engine))
        monkeypatch.setattr(ingest, "duckdb_write_lock", lambda **_: nullcontext())
        monkeypatch.setattr(ingest, "END", BASE_DAY)
        monkeypatch.setattr(observation, "END", BASE_DAY)
        monkeypatch.setattr(ingest, "fetch_sina", lambda _: dict(SINA))
        monkeypatch.setattr(ingest, "fetch_tencent", lambda _: list(TENCENT))
        monkeypatch.setattr(ingest, "check_announcements", lambda _: {
            "through": str(DAY), "status": "checked_no_unreviewed_event",
        })
        yield engine
    finally:
        engine.dispose()


def test_market_publication_reuses_the_verified_sources_and_observer_lineage(
    memory_market,
) -> None:
    first = ingest.run(DAY, publish=True)
    repeated = ingest.run(DAY, publish=True)
    assert first["status"] == "market_published"
    assert repeated["status"] == "market_row_reused"
    assert first["market_id"] == repeated["market_id"]
    assert first["market_available_at"] == repeated["market_available_at"]
    assert all(v["unchanged"] for v in repeated["raw_receipts"].values())
    with Session(memory_market) as db:
        assert db.scalar(select(func.count()).select_from(RawVendorSnapshot)) == 3
        assert db.scalar(select(func.count()).select_from(RawDailyBar)) == 2
        assert db.scalar(select(func.count()).select_from(DailyBarSourceCompare)) == 1
        native = db.connection().connection.driver_connection
        now = datetime.now(observation.SHANGHAI)
        evidence = observation._bar_availability(native, DAY, now)[DAY]
        assert evidence.comparison_id == first["comparison_id"]
        assert evidence.notice_hash == first["raw_receipts"][ingest.NOTICE_SOURCE]["sha256"]


def test_approved_cash_dividend_can_resume_first_publication_and_verify_read_lineage(
    memory_market, monkeypatch,
) -> None:
    ex = datetime.now(ingest.SHANGHAI).date() + timedelta(days=7)
    issuer, peer = distribution_evidence(ex, monkeypatch)
    assessment = {
        "through": str(DAY), "status": "requires_event_review",
        "events_to_review": [{"date": str(DAY), "title": issuer["title"], "path": NOTICE_PATH}],
        "exchange_suspensions": [], "sse_distribution_dates": [str(DAY)],
        "eastmoney_distribution_dates": [str(DAY)], "eastmoney_notice_refs": [(str(DAY), "test")],
    }
    monkeypatch.setattr(ingest, "check_announcements", lambda _: assessment)
    monkeypatch.setattr(ingest, "dividend_dates", lambda: [peer["detail"]])
    first = ingest.run(DAY, publish=True)
    assert first["status"] == "retained_raw_only"
    with Session(memory_market) as db:
        TradingCalendarRepository().upsert_many(db, records=[
            TradingDayRecord("SH", ex + timedelta(days=offset)) for offset in (-1, 0, 1)
        ], source_name="test_calendar")
        accepted = distribution.publish_distribution(db, issuer, peer, baseline=BASE_DAY)
        again = distribution.publish_distribution(db, issuer, peer, baseline=BASE_DAY)
        assert accepted["status"] == "distribution_published"
        assert again["status"] == "distribution_reused"
        assert accepted["action_id"] == again["action_id"]
        assert all(item["unchanged"] for item in again["raw_receipts"].values())
    monkeypatch.setattr(ingest, "_body", lambda *_args, **_kwargs: TEST_PDF)
    cleared = ingest.run(DAY, publish=True)
    assert cleared["status"] == "market_published"
    assert cleared["raw_receipts"][ingest.SINA_SOURCE]["id"] == (
        first["raw_receipts"][ingest.SINA_SOURCE]["id"]
    )
    assert cleared["raw_receipts"][ingest.NOTICE_SOURCE]["id"] > (
        first["raw_receipts"][ingest.NOTICE_SOURCE]["id"]
    )
    assert cleared["announcement_check"]["reviewed_distributions"][0]["ex_date"] == str(ex)
    with Session(memory_market) as db:
        native = db.connection().connection.driver_connection
        now = datetime.now(ingest.SHANGHAI)
        assert observation._bar_availability(native, DAY, now)[DAY].comparison_id == (
            cleared["comparison_id"]
        )
        action, = observation._action_availability(native, ex, now).values()
        assert action.disclosed_on == DAY

    assessment["eastmoney_notice_refs"] = [(str(DAY), "another-id")]
    changed_peer = ingest.run(DAY, publish=True)
    assert changed_peer["status"] == "retained_raw_only"
    assert changed_peer["announcement_check"]["events_to_review"][0]["review_reason"] == (
        "peer_distribution_changed"
    )
    assessment["eastmoney_notice_refs"] = [(str(DAY), "test")]

    notices = assessment["events_to_review"]
    assessment["events_to_review"] = []
    disappeared = ingest.run(DAY, publish=True)
    assert disappeared["status"] == "retained_raw_only"
    assert disappeared["announcement_check"]["events_to_review"][0]["review_reason"] == (
        "previously_approved_notice_missing"
    )
    assessment["events_to_review"] = notices

    monkeypatch.setattr(ingest, "_body", lambda *_args, **_kwargs: b"%PDF-1.4 changed")
    revised = ingest.run(DAY, publish=True)
    assert revised["status"] == "retained_raw_only"
    assert revised["announcement_check"]["events_to_review"][0]["observed_pdf_sha256"]
    with Session(memory_market) as db:
        native = db.connection().connection.driver_connection
        assert db.scalar(select(func.count()).select_from(CorporateAction)) == 1
        with pytest.raises(ValueError, match="later ETF provider or announcement"):
            observation._bar_availability(native, DAY, datetime.now(ingest.SHANGHAI))


def test_late_cash_distribution_only_preserves_raw_evidence(memory_market, monkeypatch) -> None:
    issuer, peer = distribution_evidence(DAY + timedelta(days=3), monkeypatch)
    with Session(memory_market) as db:
        result = distribution.publish_distribution(db, issuer, peer, baseline=BASE_DAY)
        assert result["status"] == "distribution_missed_ex_open"
        assert db.scalar(select(func.count()).select_from(CorporateAction)) == 0
        assert db.scalar(select(func.count()).select_from(RawVendorSnapshot)) == 2


def test_issuer_text_cannot_be_paired_with_another_cash_distribution(monkeypatch) -> None:
    issuer, _ = distribution_evidence(DAY + timedelta(days=7), monkeypatch)
    text = distribution.issuer_text(TEST_PDF)
    with pytest.raises(ValueError, match="issuer PDF ex_date differs"):
        distribution.check_issuer({**issuer, "ex_date": "2024-11-21"}, text)


def test_market_transaction_time_alone_cannot_certify_pre_open_visibility(
    memory_market, monkeypatch,
) -> None:
    ex = datetime.now(ingest.SHANGHAI).date() + timedelta(days=7)
    issuer, peer = distribution_evidence(ex, monkeypatch)
    confirm_release = distribution.confirm_release
    monkeypatch.setattr(distribution, "confirm_release", lambda *_: None)
    with Session(memory_market) as db:
        TradingCalendarRepository().upsert_many(db, records=[
            TradingDayRecord("SH", ex + timedelta(days=offset)) for offset in (-1, 0, 1)
        ], source_name="test_calendar")
        result = distribution.publish_distribution(db, issuer, peer, baseline=BASE_DAY)
        assert result["status"] == "distribution_visibility_unconfirmed"
        native = db.connection().connection.driver_connection
        assert db.scalar(select(func.count()).select_from(CorporateAction)) == 1
        with pytest.raises(ValueError, match="raw batch is missing"):
            observation._action_availability(native, ex, datetime.now(ingest.SHANGHAI))

        monkeypatch.setattr(distribution, "confirm_release", confirm_release)
        retry = distribution.publish_distribution(db, issuer, peer, baseline=BASE_DAY)
        assert retry["status"] == "distribution_reused"
        assert retry["action_id"] == result["action_id"]
        assert ex in observation._action_availability(native, ex, datetime.now(ingest.SHANGHAI))


def test_quote_conflict_is_retained_without_an_eligible_raw_or_market_row(
    memory_market, monkeypatch,
) -> None:
    monkeypatch.setattr(ingest, "fetch_tencent", lambda _: [*TENCENT[:2], "4.019", *TENCENT[3:]])
    result = ingest.run(DAY, publish=True)
    assert result["status"] == "retained_raw_only"
    assert "reconciliation" in result["source_errors"]
    with Session(memory_market) as db:
        assert db.scalar(select(func.count()).select_from(RawVendorSnapshot)) == 3
        assert db.scalar(select(func.count()).select_from(RawDailyBar)) == 0
        assert DailyBarRepository().get_by_key(
            db, symbol=ingest.SYMBOL, trade_date=DAY, adjust_type="none",
        ) is None


def test_unreviewed_event_does_not_publish(
    memory_market, monkeypatch,
) -> None:
    monkeypatch.setattr(ingest, "check_announcements", lambda _: {
        "through": str(DAY), "status": "requires_event_review",
    })
    assert ingest.run(DAY, publish=True)["status"] == "retained_raw_only"
    with Session(memory_market) as db:
        assert db.scalar(select(func.count()).select_from(RawVendorSnapshot)) == 3
        assert db.scalar(select(func.count()).select_from(RawDailyBar)) == 0


def test_revised_provider_consensus_cannot_overwrite_a_published_market_key(
    memory_market, monkeypatch,
) -> None:
    previous = ingest.run(DAY, publish=True)
    monkeypatch.setattr(ingest, "fetch_sina", lambda _: {**SINA, "close": 4.019})
    monkeypatch.setattr(ingest, "fetch_tencent", lambda _: [*TENCENT[:2], "4.019", *TENCENT[3:]])
    blocked = ingest.run(DAY, publish=True)
    assert blocked["status"] == "publication_blocked"
    assert all(source in blocked["raw_receipts"] for source in (
        ingest.SINA_SOURCE, ingest.TENCENT_SOURCE, ingest.NOTICE_SOURCE,
    ))
    with Session(memory_market) as db:
        assert db.scalar(select(func.count()).select_from(RawVendorSnapshot)) == 5
        assert db.scalar(select(func.count()).select_from(RawDailyBar)) == 2
        original = DailyBarRepository().get_by_key(
            db, symbol=ingest.SYMBOL, trade_date=DAY, adjust_type="none",
        )
        assert original.selected_raw_id == previous["selected_raw_id"]
        assert original.updated_at == previous["market_available_at"]
        assert original.close == Decimal("4.018")
        native = db.connection().connection.driver_connection
        with pytest.raises(ValueError, match="later ETF provider or announcement evidence"):
            observation._bar_availability(native, DAY, datetime.now(observation.SHANGHAI))


def test_observer_rejects_a_receipt_body_that_drifted_from_its_checksum(memory_market) -> None:
    publication = ingest.run(DAY, publish=True)
    with Session(memory_market) as db:
        quote = db.get(RawVendorSnapshot, publication["raw_receipts"][ingest.TENCENT_SOURCE]["id"])
        quote.raw_payload = {**quote.raw_payload, "rows": [[*TENCENT[:2], "4.020", *TENCENT[3:]]]}
        db.commit()
        native = db.connection().connection.driver_connection
        with pytest.raises(ValueError, match="archived ETF evidence checksum mismatch"):
            observation._bar_availability(native, DAY, datetime.now(observation.SHANGHAI))
