"""Archived pages are untrusted even if a prior job reported success."""

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D, localcontext

import duckdb
import pytest

from scripts.ingest.eastmoney import valuation_share_evidence as shares

DAY = date(2025, 5, 1)
START = datetime(2025, 5, 3, tzinfo=UTC)
SYMBOL = "600000.SH"


def packet(n=1, **last):
    rows = [
        {
            "SECURITY_CODE": str(600000+i), "SECUCODE": f"{600000+i}.SH",
            "TRADE_DATE": str(DAY), "CLOSE_PRICE": 10, "TOTAL_SHARES": 6555,
            "FREE_SHARES_A": 5000, "NOTLIMITED_MARKETCAP_A": 50000,
            "SECURITY_NAME_ABBR": "never exported",
        }
        for i in range(n)
    ]
    rows[-1].update(last)
    pages = []
    count = (n + 499)//500
    for i in range(count):
        text = json.dumps(dict(success=True, result=dict(
            count=n, pages=count, data=rows[i*500:(i+1)*500],
        )))
        payload = dict(
            page=i+1, target_trade_date=str(DAY), endpoint=shares.REPORT, response_json=text,
            fetched_at_utc=(START + timedelta(seconds=i+1)).isoformat(),
        )
        pages.append((
            i+10, DAY, shares.SOURCE, shares.DATASET, shares.evidence_hash(text),
            json.dumps(payload),
        ))
    common = dict(
        publication_scope="raw_only", code_version="source-v1", observed_at_utc=START.isoformat(),
        pit_verified=False,
    )
    params = dict(
        **common, endpoint=shares.VALUATION_HISTORY_HOST + "/api/data/v1/get",
        report_name=shares.REPORT, filter=shares._filter(DAY), page_size=500,
        supplier_trade_date_verified=False,
    )
    number = f"pv_hist_{DAY:%Y%m%d}_123456"
    job = dict(
        **common, target_trade_date=str(DAY), supplier_total=n, batch_no=number, batch_id=7,
        supplier_trade_date_verified=True, collection_mode="historical_raw_only", pages=count,
        raw_page_hashes=[row[4] for row in pages],
    )
    batch = shares.Batch(
        7, number, 3, n, START, START + timedelta(seconds=30), json.dumps(params), json.dumps(job),
    )
    return batch, pages


@pytest.fixture
def archive():
    with duckdb.connect(":memory:") as db:
        db.execute("""
            CREATE SCHEMA raw;
            CREATE SCHEMA metadata;
            CREATE TABLE raw.import_batch(
                id INT, batch_no VARCHAR, source_name VARCHAR, source_type VARCHAR,
                dataset VARCHAR, status VARCHAR, row_count INT, accepted_count INT,
                rejected_count INT, started_at TIMESTAMPTZ, finished_at TIMESTAMPTZ,
                request_params JSON
            );
            CREATE TABLE raw.vendor_snapshot(
                id INT, snapshot_date DATE, source_name VARCHAR, dataset VARCHAR,
                row_hash VARCHAR, raw_payload JSON, batch_id INT
            );
            CREATE TABLE metadata.job_log(
                id INT, batch_id INT, job_name VARCHAR, job_type VARCHAR, status VARCHAR,
                rows_read INT, rows_inserted INT, rows_updated INT, rows_failed INT,
                started_at TIMESTAMPTZ, finished_at TIMESTAMPTZ, metadata JSON
            );
        """)
        b, pages = packet(501)
        db.execute("""
            INSERT INTO raw.import_batch VALUES
              (7, ?, 'eastmoney', 'api', ?, 'success', 501, 501, 0, ?, ?, ?)
        """, [b.batch_no, shares.DATASET, b.started, b.finished, b.params])
        db.execute("""
            INSERT INTO metadata.job_log VALUES
              (3, 7, ?, 'import', 'success', 501, 501, 0, 0, ?, ?, ?)
        """, [shares.JOB, b.started, b.finished, b.metadata])
        db.executemany("INSERT INTO raw.vendor_snapshot VALUES (?,?,?,?,?,?,7)", pages)
        yield db


def test_two_page_roundtrip_uses_only_one_read_transaction(archive, monkeypatch):
    calls = []

    def read(path, *, read_only, config):
        assert read_only and config["max_temp_directory_size"] == "0B" and config["threads"] == 1
        calls.append(True)
        return archive

    monkeypatch.setattr(duckdb, "connect", read)
    assert shares._batch(archive, DAY-timedelta(days=1)) is None
    batch, job, rows, digest = shares._archive(DAY)
    assert (batch, job, len(rows), len(digest)) == (7, 3, 501, 64)
    assert rows[SYMBOL] == (D(10), D(5000), "eastmoney", "2025-05-03T00:00:01+00:00")
    assert calls == [True]


@pytest.mark.parametrize("change", [
    "UPDATE raw.import_batch SET status='partial'",
    "UPDATE raw.import_batch SET source_name='other'",
    "UPDATE metadata.job_log SET rows_failed=1",
    "UPDATE metadata.job_log SET status='running'",
    "INSERT INTO metadata.job_log SELECT * FROM metadata.job_log",
    """INSERT INTO metadata.job_log SELECT * REPLACE(8 AS id,'failed' AS status)
       FROM metadata.job_log""",
    "INSERT INTO raw.import_batch SELECT * REPLACE(8 AS id) FROM raw.import_batch",
    "UPDATE raw.vendor_snapshot SET batch_id=9 WHERE id=11",
])
def test_failed_divergent_or_duplicate_receipts_never_fall_back(archive, change):
    archive.execute(change)
    with pytest.raises(shares.Rejected):
        shares._batch(archive, DAY)


@pytest.mark.parametrize("change", [
    "UPDATE raw.vendor_snapshot SET source_name='other' WHERE id=10",
    "UPDATE raw.vendor_snapshot SET dataset='other' WHERE id=11",
    "UPDATE raw.vendor_snapshot SET snapshot_date='2025-05-03' WHERE id=11",
    "UPDATE raw.vendor_snapshot SET row_hash='different' WHERE id=10",
    "DELETE FROM raw.vendor_snapshot WHERE id=10",
    "INSERT INTO raw.vendor_snapshot SELECT * FROM raw.vendor_snapshot WHERE id=11",
    "UPDATE raw.vendor_snapshot SET id=15 WHERE id=10",
    """UPDATE raw.vendor_snapshot SET raw_payload=
       json_object('oversized',repeat('x',1048576)) WHERE id=10""",
])
def test_every_raw_page_is_checked_even_if_the_target_is_on_the_first(archive, change):
    archive.execute(change)
    with pytest.raises(shares.Rejected):
        shares._verify(DAY, shares._batch(archive, DAY), shares._pages(archive, 7))


@pytest.mark.parametrize("fields", [
    {"FREE_SHARES_A": 5}, {"TOTAL_SHARES": 1}, {"FREE_SHARES_A": 0},
    {"NOTLIMITED_MARKETCAP_A": "50000.000001"}, {"TOTAL_SHARES": "5555.1"},
    {"FREE_SHARES_A": None}, {"CLOSE_PRICE": True}, {"TRADE_DATE": "2025-05-02"},
    {"SECURITY_CODE": "600000", "SECUCODE": SYMBOL}, {"SECUCODE": "600500.SZ"},
])
def test_exact_units_and_cross_page_keys(fields):
    batch, pages = packet(501, **fields)
    with pytest.raises(ValueError):
        shares._verify(DAY, batch, pages)


def test_manifest_and_page_timestamps_cannot_be_relabelled():
    batch, pages = packet()
    job = json.loads(batch.metadata)
    for update in (dict(supplier_trade_date_verified=False), dict(batch_id=3),
                   dict(pages=True), dict(supplier_total=True), dict(batch_id=7.0),
                   dict(raw_page_hashes=["0"*64]), dict(code_version="other")):
        with pytest.raises(shares.Rejected):
            shares._verify(DAY, batch._replace(metadata=json.dumps(job | update)), pages)
    payload = json.loads(pages[0][-1])
    for clock in ("2025-05-01T00:00:00+00:00", "2025-05-04T12:00:00+00:00", "2025-05-03"):
        altered = (*pages[0][:-1], json.dumps(dict(payload, fetched_at_utc=clock)))
        with pytest.raises(shares.Rejected):
            shares._verify(DAY, batch, [altered])
    with pytest.raises(shares.Rejected, match="duplicate_json_key"):
        shares._object('{"total":123,"total":124}')


def test_bidirectional_universe_and_exact_all_market_price_gates():
    batch, pages = packet(20)
    rows, _ = shares._verify(DAY, batch, pages)
    market = {s: D(10) for s in rows}
    assert len(shares._confirm(market, rows)) == 20
    for key in ("600018.SH", "600019.SH"):
        market.pop(key)
        if len(market) == 19:
            assert len(shares._confirm(market, rows)) == 19  # 95% inclusive
    with pytest.raises(shares.Rejected, match="coverage"):
        shares._confirm(market, rows)
    market.update({"other-A": D(10), "other-B": D(10)})
    with pytest.raises(shares.Rejected, match="coverage"):
        shares._confirm(market, {s: v for s, v in rows.items() if s in market})
    market = {s: D(10) for s in rows}
    market["600019.SH"] += D("0.0001")
    with pytest.raises(shares.Rejected, match="market_close_mismatch"):
        shares._confirm(market, rows)


def test_verified_review_has_independent_precision_and_bounded_scope(monkeypatch):
    with duckdb.connect() as warm:
        warm.execute("""
            CREATE SCHEMA market;
            CREATE TABLE market.daily_bar AS SELECT '600000.SH' symbol,
              DATE '2025-05-01' trade_date, 10.0 AS close, 'stock' security_type,
              'none' adjust_type, 'trusted' quality_status, false is_suspect;
        """)
        day = DAY
        batch, pages = packet()

        def archived(d):
            assert d == day
            return (7, 3, *shares._verify(day, batch, pages))

        monkeypatch.setattr(shares, "_archive", archived)
        with localcontext(prec=2):
            result = shares.review(warm, [day], [SYMBOL], valuation=False)
        assert len(result.shares) == 1 and result.receipts[0]["status"] == "reviewed"
        with pytest.raises(ValueError):
            shares.review(warm, [day+timedelta(days=i) for i in range(121)], [SYMBOL],
                          valuation=False)
        with pytest.raises(ValueError):
            shares.review(warm, [day], [], valuation=False)
        with pytest.raises(shares.Rejected, match="missing_valuation_view"):
            shares.review(warm, [day], [SYMBOL], valuation=True)
        warm.execute("""
            CREATE SCHEMA research;
            CREATE TABLE research.valuation_history AS SELECT DATE '2025-05-01' trade_date;
        """)
        reviewed = shares.review(warm, [day], [SYMBOL], valuation=False)
        assert not reviewed.shares
        assert reviewed.receipts[0]["reason"] == "already_published_day"
