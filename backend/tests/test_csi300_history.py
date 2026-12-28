"""Isolated DuckDB tests for point-in-time boundaries and atomic CSI publication."""

import json
from base64 import b64encode
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256

import pytest
from sqlalchemy import create_engine, select, text, update
from sqlalchemy.orm import Session

from app.models.market import AlternativeDataSnapshot as Snapshot, DailyBar, TradingCalendar
from app.models.raw import ImportBatch, RawVendorSnapshot
from app.models.system import JobLog
from app.repositories.market import index_history as repo
from app.services import alternative_data_supply as supply, csi300_history as history
from scripts.ingest import publish_csi300_total_return as publish

DAYS = [date(2024, 12, 25)+timedelta(days=i) for i in (0, 1, 2, 5, 6)]
STAMP = datetime(2025, 1, 2, tzinfo=UTC)
D = Decimal


def hash_of(value):
    return sha256(history.canonical(value)).hexdigest()


def seed_receipt(db, ids, code, rows):
    batch_id, snap_id = ids
    req = dict(endpoint=publish.ENDPOINT, indexCode=code, startDate="20241225", endDate="20241231")
    body = history.canonical(dict(code="200", success=True, data=rows))
    envelope = dict(
        request=req, response=dict(
            body_base64=b64encode(body).decode(), body_sha256=sha256(body).hexdigest(), status=200,
        ),
    )
    row_hash = hash_of(envelope)
    meta = dict(
        request=req, started_at_utc=STAMP.isoformat(), observed_at_utc=STAMP.isoformat(),
        scope="raw_only", pit_verified=False, market_published=False, raw_snapshot_refs=[
            dict(
                snapshot_id=snap_id, origin_batch_id=batch_id, inserted=True, sha256=row_hash,
                bytes=len(history.canonical(envelope)),
            ),
        ],
    )
    db.add(ImportBatch(
        id=batch_id, batch_no=str(batch_id), dataset=publish.PROBE, source_name=history.SOURCE,
        source_type="api", status="success", request_params=meta, started_at=STAMP,
        finished_at=STAMP, row_count=1, accepted_count=1,
    ))
    db.add(RawVendorSnapshot(
        id=snap_id, batch_id=batch_id, source_name=history.SOURCE, dataset=publish.PROBE,
        raw_payload=envelope, snapshot_date=DAYS[-1], row_hash=row_hash,
    ))
    return [batch_id, snap_id, row_hash, STAMP.isoformat()]


@pytest.fixture
def seeded(monkeypatch):
    engine = create_engine("duckdb:///:memory:")
    with engine.begin() as con:
        for schema in ("raw", "market", "metadata"):
            con.execute(text(f"CREATE SCHEMA {schema}"))
        for table in (Snapshot, DailyBar, TradingCalendar, RawVendorSnapshot, ImportBatch, JobLog):
            table.__table__.create(con)

    with Session(engine) as db:
        price, total = [], []
        for i, d in enumerate(DAYS, 1):
            for exchange in ("SH", "SZ"):
                db.add(TradingCalendar(exchange=exchange, trade_date=d, is_open=True))
            db.add(DailyBar(
                trade_date=d, symbol=history.PRICE, security_type="index", adjust_type="none",
                open=100, high=100, low=100, close=100, source_name="control", selected_raw_id=i,
                quality_status="trusted", is_suspect=False,
            ))
            price.append(dict(
                tradeDate=d.strftime("%Y%m%d"), indexCode="000300",
                indexNameEnAll="CSI 300 Index", close=100,
            ))
            total.append(dict(
                tradeDate=d.strftime("%Y%m%d"), indexCode=history.CODE, close=150,
                indexNameCnAll="沪深300全收益指数", indexNameCn="300收益",
                indexNameEn="CSI 300 TRI",
                indexNameEnAll="CSI 300 Total Return Index", tradingVol=1, tradingValue=1,
                consNumber=300, change=0, changePct=0,
            ))
        price_pin = seed_receipt(db, publish.PRICE_RECEIPT, "000300", price)
        pin = seed_receipt(db, publish.RECEIPTS[0], history.CODE, total)
        db.commit()
    monkeypatch.setattr(publish, "RECEIPTS", publish.RECEIPTS[:1])
    monkeypatch.setattr(publish, "PRICE_SHA", price_pin[2])
    monkeypatch.setattr(publish, "RECEIPTS_SHA", hash_of([pin]))
    monkeypatch.setattr(history, "FIRST", DAYS[0])
    monkeypatch.setattr(history, "LAST", DAYS[-1])
    monkeypatch.setattr(history, "SESSIONS", 5)
    monkeypatch.setattr(history, "PRICE_HASH", history.digest(dict.fromkeys(DAYS, D(100))))
    prices = [(d, D("100.0000"), "control", i) for i, d in enumerate(DAYS, 1)]
    monkeypatch.setattr(
        history, "PRICE_OBSERVATIONS", sha256(json.dumps(prices, default=str).encode()).hexdigest(),
    )
    monkeypatch.setattr(history, "LEVEL_HASH", history.digest(dict.fromkeys(DAYS, D(150))))
    monkeypatch.setattr(history, "HISTORY_HASH", hash_of([
        [d.isoformat(), "150.0000000000", *pin, i] for i, d in enumerate(DAYS)
    ]))
    yield engine
    engine.dispose()


def test_publish_is_insert_only_audited_and_market_stands_alone(seeded):
    with Session(seeded) as db:
        first = publish.check(db)
        assert first["dry_run"] and not first["existing"] and not first["inserted"]
        result = publish.publish_logged(db)
        assert result["inserted"] == 5 and not result["existing"]
        duplicate = publish.publish_logged(db)
        assert duplicate["inserted"] == 0 and duplicate["existing"] == 5
        jobs = db.scalars(select(JobLog).order_by(JobLog.id)).all()
        assert [(r.status, r.rows_inserted) for r in jobs] == [("success", 5), ("success", 0)]
        assert jobs[0].metadata_["daily_provenance_sha256"] == history.HISTORY_HASH
        assert db.scalar(select(RawVendorSnapshot.id)) is not None
    with seeded.begin() as con:
        RawVendorSnapshot.__table__.drop(con)
        ImportBatch.__table__.drop(con)
    with Session(seeded) as db:
        price, total = history.verified_history(db)
        assert price == dict.fromkeys(DAYS, D(100)) and total == dict.fromkeys(DAYS, D(150))


def test_readback_failure_rolls_back_and_retains_job_failure(seeded, monkeypatch):
    insert = repo.insert_levels

    def damaged(db, records):
        records[-1]["attributes"]["row_index"] = 0
        insert(db, records)

    monkeypatch.setattr(repo, "insert_levels", damaged)
    with Session(seeded) as db, pytest.raises(ValueError, match="provenance"):
        publish.publish_logged(db)
    with Session(seeded) as db:
        assert repo.dataset_history(db, history.DATASET) == []
        row = db.scalars(select(JobLog)).one()
        assert row.status == "failed" and not row.rows_inserted
        assert "provenance" in row.error_message


def test_legacy_rows_including_extra_items_never_silently_change(seeded):
    with Session(seeded) as db:
        record = dict(
            dataset=history.DATASET, item_key="wrong", snapshot_date=DAYS[0], source_name="other",
            level_text="12345678901234.1234567890", attributes={},
        )
        repo.insert_levels(db, [record])
        db.commit()
        with pytest.raises(ValueError, match="dates"):
            publish.publish_logged(db)
    with Session(seeded) as db:
        assert repo.dataset_history(db, history.DATASET) == [
            (DAYS[0], "other", "wrong", None, None, record["level_text"], "{}"),
        ]


def test_each_control_and_raw_boundary_is_mandatory(seeded):
    batch, snapshot = publish.RECEIPTS[0]
    with Session(seeded) as db:
        for table, field, value in (
            (ImportBatch, "status", "failed"),
            (RawVendorSnapshot, "batch_id", batch+1),
            (RawVendorSnapshot, "row_hash", "a"*64),
            (TradingCalendar, "is_open", False),
            (DailyBar, "selected_raw_id", -1),
            (DailyBar, "source_name", "other"),
            (DailyBar, "is_suspect", True),
        ):
            statement = update(table).values(**{field: value})
            if table is ImportBatch:
                statement = statement.where(table.id == batch)
            if table is RawVendorSnapshot:
                statement = statement.where(table.id == snapshot)
            db.execute(statement)
            with pytest.raises(ValueError):
                publish.check(db, publish=True)
            db.rollback()
        assert not repo.dataset_history(db, history.DATASET)


def test_no_data_from_failed_batch_in_daily_registry():
    assert all(b != 20741 for b, _ in publish.RECEIPTS) and len(set(publish.RECEIPTS)) == 12
    spec = supply.DATASET_SUPPLY_REGISTRY[history.DATASET]
    assert spec.pit_semantics == supply.PitSemantics.HISTORY_SERIES and spec.factor_family is None
    assert spec.min_expected_rows == history.SESSIONS
    with pytest.raises(ValueError, match="duplicate"):
        history.decode('{"close": 1, "close": 2}')
    with pytest.raises(ValueError, match="nonfinite"):
        history.decode('{"close": NaN}')
    for text_value in ("0", "-1", "1234.12345678901", "NaN", "1e20"):
        with pytest.raises(ValueError, match="invalid"):
            history.positive(text_value)
    top = "99999999999999999999.1234567890"
    assert history.positive(top) == D(top)
    for non_number in (True, "4", 0.1, None):
        with pytest.raises(ValueError):
            publish.number(non_number)


def test_tampered_research_flags_and_identity_fail_closed(seeded):
    with Session(seeded) as db:
        publish.publish_logged(db)
        for values in (
            {"source_name": "other"}, {"item_key": "000300"}, {"symbol": history.PRICE},
            {"rank": 1}, {"value": None}, {"value": 149},
        ):
            db.execute(
                update(Snapshot).where(Snapshot.snapshot_date == DAYS[1]).values(**values)
            )
            with pytest.raises(ValueError):
                history.verified_history(db)
            db.rollback()
        attrs = db.scalar(select(Snapshot.attributes).where(Snapshot.snapshot_date == DAYS[1]))
        for key, value in (
            ("pit_verified", True), ("research_only", False), ("research_only", 1),
            ("batch_id", 20741), ("row_index", 0), ("observed_at_utc", "2000-01-01"),
        ):
            db.execute(
                update(Snapshot).where(Snapshot.snapshot_date == DAYS[1]).values(
                    attributes={**attrs, key: value},
                )
            )
            with pytest.raises(ValueError):
                history.verified_history(db)
            db.rollback()
        assert history.verified_history(db)[1][DAYS[1]] == D(150)


def test_change_checks_and_identity_apply_even_with_the_original_pin(seeded, monkeypatch):
    original = publish.receipt
    with Session(seeded) as db:
        for changes in (
            {"change": 2}, {"changePct": 1}, {"indexCode": "000300"},
            {"indexNameEnAll": "CSI 300 Index"}, {"tradingValue": 0}, {"close": "150"},
        ):
            def tamper(db, ids, days, updates=changes):
                pin, rows = original(db, ids, days)
                if ids != publish.PRICE_RECEIPT:
                    day, quote = rows[-1]
                    rows[-1] = (day, {**quote, **updates})
                return pin, rows

            monkeypatch.setattr(publish, "receipt", tamper)
            with pytest.raises(ValueError):
                publish.check(db, publish=True)
            assert repo.dataset_history(db, history.DATASET) == []
