import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.data_sources import eastmoney_period_statements as src
from app.models.raw import ImportBatch, RawVendorSnapshot
from scripts.ingest import annual_evidence as store, collect_period_statements as collector

KEY = ("BALANCE", "2016-09-30", "all", 1)


def response(**overrides):
    row = dict.fromkeys(src.tables.COLUMNS["BALANCE"])
    row.update(
        SECUCODE="000001.SZ", SECURITY_CODE="000001", SECURITY_TYPE_CODE="058001001",
        ORG_CODE="10004085", DATA_STATE="2", DATE_TYPE_CODE="004", REPORT_TYPE_CODE="001",
        NOTICE_DATE="2018-03-05 00:00:00", REPORT_DATE=KEY[1], TOTAL_ASSETS="100.3456",
    )
    row.update(overrides)
    result = dict(count=1, pages=1, data=[row])
    return json.dumps(dict(success=True, code=0, result=result))


def test_period_precision_and_late_notice():
    count, rows = src.parse(response(), *KEY)
    assert count == 1
    assert rows[0]["TOTAL_ASSETS"] == Decimal("100.3456")
    assert rows[0]["TOTAL_EQUITY"] is None
    assert rows[0]["NOTICE_DATE"].startswith("2018")
    with pytest.raises(ValueError):
        src.params("BALANCE", "2016-12-31", "all", 1)
    with pytest.raises(ValueError):
        src.params(*KEY[:3], 13)


@pytest.mark.parametrize("change", [
    dict(SECURITY_CODE="123456"), dict(REPORT_DATE="2017-09-30"),
    dict(NOTICE_DATE="2016-09-29"), dict(DATE_TYPE_CODE="001"), dict(TOTAL_ASSETS="inf"),
])
def test_reject_bad_period_or_amount(change):
    with pytest.raises(ValueError):
        src.parse(response(**change), *KEY)


def test_reject_page_drift_duplicates_and_missing_pages():
    first = (2, [{"SECUCODE": "000001.SZ"}])
    second = (2, [{"SECUCODE": "000002.SZ"}])
    assert len(src.complete([first, second])) == 2
    for parts in ([first], [first, first], [second, first], [first, (3, second[1])]):
        with pytest.raises(ValueError):
            src.complete(parts)
    with pytest.raises(ValueError):
        src.parse(response().replace('"count": 1', '"count": 2'), *KEY)


def test_period_receipt_replay_and_no_fetch(monkeypatch):
    engine = create_engine("duckdb:///:memory:")
    with engine.begin() as conn:
        conn.execute(text("CREATE SCHEMA raw"))
        ImportBatch.__table__.create(conn)
        RawVendorSnapshot.__table__.create(conn)
    cap = store.Capture(
        collector.request(KEY), datetime.now(UTC) - timedelta(seconds=5), response(), 1,
    )
    with Session(engine, autoflush=False) as db, db.begin():
        ids = store._append(db, [cap])
        assert len(ids) == 1 and not store._append(db, [cap])
        batch, saved = next(store._captures(db, ids, dataset=collector.DATASET))
        assert saved.packet()["scope"] == "raw_only"
        assert saved.packet()["pit_verified"] is False
        prior = {saved.request.key: (batch, saved)}
    engine.dispose()
    monkeypatch.setattr(src, "fetch", lambda *_: pytest.fail("unexpected request"))
    assert collector.gather([KEY], prior, object())[KEY][0] == 1


def test_repeated_failure_does_not_hide_other_tables(monkeypatch):
    class Pool:
        def map(self, func, keys):
            return map(func, keys)

    def fetch(report, *_):
        if report == "INCOME":
            raise TimeoutError
        return response()

    monkeypatch.setattr(src, "fetch", fetch)
    monkeypatch.setattr(collector, "save", lambda group: [(19, group[1])])
    existing = {}
    parts = collector.gather([("INCOME", *KEY[1:]), KEY], existing, Pool())
    assert list(parts) == [KEY]
    assert existing[collector.request(KEY).key][0] == 19


def test_cross_table_issuer_change_is_not_a_verified_triple(monkeypatch):
    def gather(keys, *_):
        return {
            key: (1, [{"SECUCODE": "000001.SZ", "ORG_CODE": "2" if key[0] == "INCOME" else "1"}])
            for key in keys
        }

    monkeypatch.setattr(collector, "gather", gather)
    result = collector.audit_period(KEY[1], KEY[2], {}, None)
    assert result["all_three"] == 1 and result["same_issuer"] == 0
