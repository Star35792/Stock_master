"""In-memory only. The HTTP adapter is replaced by four synthetic annual responses."""

from base64 import b64encode
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.data_sources import csi_dividend as source
from app.models.market import AlternativeDataSnapshot as Snapshot, TradingCalendar
from app.models.raw import ImportBatch, RawVendorSnapshot
from app.models.system import JobLog
from app.repositories.market import index_history as repo
from app.services import (
    alternative_data_supply as supply,
    csi_dividend_capture as capture,
    csi_dividend_history as history,
)
from app.services.csi300_history import canonical, digest
from scripts.ingest import (
    csi_dividend_receipt as archive,
    publish_csi_dividend_total_return as script,
)

DAYS = [date.fromisoformat(s) for s in ("20211230", "20211231", "20220104", "20220105")]
PRICE, GROSS = "000922", "H00922"


def _row(code, i):
    cn, short, en, label = script.NAMES[code]
    rises = code == GROSS and i == 2
    return dict(
        tradeDate=DAYS[i].strftime("%Y%m%d"),
        indexCode=code,
        indexNameCnAll=cn,
        indexNameCn=short,
        indexNameEnAll=en,
        indexNameEn=label,
        consNumber=100,
        open=None,
        high=None,
        low=None,
        tradingVol=100,
        tradingValue=10,
        close=100 if code == PRICE else 200 + int(i >= 2),
        change=int(rises),
        changePct=0.5 if rises else 0,
    )


def _response(year, code):
    rows = [_row(code, i) for i, d in enumerate(DAYS) if d.year == year]
    data = canonical(dict(success=True, code="200", data=rows))
    return dict(
        body_sha256=sha256(data).hexdigest(),
        status=200,
        body_base64=b64encode(data).decode(),
        truncated=False,
    )


@pytest.fixture
def memory(monkeypatch):
    engine = create_engine("duckdb:///:memory:")
    with engine.begin() as con:
        for schema in ("raw", "market", "metadata"):
            con.execute(text(f"CREATE SCHEMA {schema}"))
        for table in (Snapshot, TradingCalendar, RawVendorSnapshot, ImportBatch, JobLog):
            table.__table__.create(con)
    with Session(engine) as db:
        for d in DAYS:
            for exchange in ("SH", "SZ"):
                db.add(TradingCalendar(exchange=exchange, trade_date=d, is_open=True))
        db.commit()
    monkeypatch.setattr(history, "FIRST", DAYS[0])
    monkeypatch.setattr(history, "LAST", DAYS[-1])
    monkeypatch.setattr(history, "SESSIONS", 4)
    monkeypatch.setattr(history, "PRICE_HASH", digest(dict.fromkeys(DAYS, Decimal(100))))
    monkeypatch.setattr(
        history,
        "LEVEL_HASH",
        digest({d: Decimal(_row(GROSS, i)["close"]) for i, d in enumerate(DAYS)}),
    )
    monkeypatch.setattr(script, "REVIEW", ("20220104",))
    monkeypatch.setattr(
        capture,
        "BODY_SHA",
        {y: tuple(_response(y, k)["body_sha256"] for k in (PRICE, GROSS)) for y in (2021, 2022)},
    )
    monkeypatch.setattr(
        source, "fetch", lambda r: _response(int(r["startDate"][:4]), r["indexCode"])
    )
    yield engine
    engine.dispose()


def test_raw_only_then_offline_sealed_publication_reuse_and_market_only_read(memory, monkeypatch):
    with Session(memory) as db:
        result = script.logged(db, capture=True)
        assert result["raw_inserted"] == 4 and not repo.dataset_history(db, history.DATASET)
        seal = result["provenance_sha256"]
        monkeypatch.setattr(source, "fetch", lambda req: pytest.fail("unexpected network"))
        assert script.logged(db, capture=True)["raw_inserted"] == 0
        assert len(db.scalars(select(ImportBatch)).all()) == 4
        preview = script.check(db)
        assert preview["dry_run"] and preview["provenance_sha256"] == seal
        assert not repo.dataset_history(db, history.DATASET)
        with pytest.raises(ValueError, match="provenance"):
            script.logged(db, publish="b" * 64)
        assert script.logged(db, publish=seal)["inserted"] == 4
        assert script.logged(db, publish=seal)["inserted"] == 0
        jobs = db.scalars(select(JobLog).order_by(JobLog.id)).all()
        assert [(j.status, j.rows_inserted) for j in jobs] == [
            ("success", 4),
            ("success", 0),
            ("failed", 0),
            ("success", 4),
            ("success", 0),
        ]
    with memory.begin() as con:
        RawVendorSnapshot.__table__.drop(con)
        ImportBatch.__table__.drop(con)
    with Session(memory) as db:
        price, gross = history.verified_history(db, provenance_sha256=seal)
        assert list(price.values()) == [100] * 4 and list(gross.values()) == [200, 200, 201, 201]
        with pytest.raises(ValueError, match="provenance"):
            history.verified_history(db, provenance_sha256="a" * 64)


def test_resume_keeps_failed_raw_and_never_borrows_a_failed_batch(memory, monkeypatch):
    fetch = source.fetch
    calls = []

    def revised(req):
        calls.append(req)
        data = fetch(req)
        if len(calls) == 2:
            data["body_base64"] = b64encode(b"revised").decode()
        return data

    monkeypatch.setattr(source, "fetch", revised)
    with Session(memory) as db:
        with pytest.raises(ValueError, match="revision"):
            script.logged(db, capture=True)
        assert len(db.scalars(select(RawVendorSnapshot)).all()) == 2
        assert db.scalars(select(ImportBatch.status).order_by(ImportBatch.id)).all() == [
            "success",
            "failed",
        ]
        with pytest.raises(ValueError, match="incomplete"):
            script.check(db)
        result = script.logged(db, capture=True)
        assert result["raw_inserted"] == 3 and len(calls) == 5 and calls[1] == calls[2]
        assert len(result["raw_refs"]) == 4 and all(pin[0] != 2 for pin in result["raw_refs"])
        assert not repo.dataset_history(db, history.DATASET)


def test_failure_to_fetch_is_audited_before_retry(memory, monkeypatch):
    def timeout(req):
        with Session(memory) as db:
            assert db.scalar(select(ImportBatch.status)) == "running"
        raise TimeoutError

    monkeypatch.setattr(source, "fetch", timeout)
    with Session(memory) as db, pytest.raises(TimeoutError):
        script.logged(db, capture=True)
    with Session(memory) as db:
        batch = db.scalars(select(ImportBatch)).one()
        assert batch.status == "failed" and batch.row_count == batch.accepted_count == 0
        assert db.scalar(select(JobLog.status)) == "failed"


def test_receipt_lineage_calendar_and_modes_are_mandatory(memory):
    with Session(memory) as db:
        with pytest.raises(ValueError, match="separate"):
            script.check(db, capture=True, publish="a" * 64)
        script.logged(db, capture=True)
        params = db.get(ImportBatch, 1).request_params
        for table, changes in (
            (ImportBatch, {"status": "failed"}),
            (ImportBatch, {"source_type": "manual"}),
            (ImportBatch, {"request_params": {**params, "observed_at_utc": "20210101"}}),
            (ImportBatch, {"request_params": {**params, "market_published": True}}),
            (ImportBatch, {"request_params": {**params, "raw_snapshot_refs": []}}),
            (RawVendorSnapshot, {"row_hash": "f" * 64}),
            (RawVendorSnapshot, {"batch_id": 2}),
            (TradingCalendar, {"is_open": False}),
        ):
            db.execute(update(table).where(table.id == 1).values(**changes))
            with pytest.raises(ValueError):
                script.check(db)
            db.rollback()
        assert script.check(db)["validated"] == 4


def test_partial_market_is_never_repaired_in_place(memory):
    with Session(memory) as db:
        seal = script.logged(db, capture=True)["provenance_sha256"]
        repo.insert_levels(
            db,
            [
                dict(
                    dataset=history.DATASET,
                    item_key=PRICE,
                    snapshot_date=DAYS[0],
                    source_name="other",
                    level_text="100.0000000000",
                    attributes={},
                )
            ],
        )
        db.commit()
        with pytest.raises(ValueError, match="dates"):
            script.logged(db, publish=seal)
        assert len(repo.dataset_history(db, history.DATASET)) == 1


def test_damaged_control_reference_rolls_back_and_readers_require_intact_market(
    memory, monkeypatch
):
    original = repo.insert_levels

    def corrupt(db, rows):
        rows[-1]["attributes"]["price"]["row_index"] = 80
        original(db, rows)

    with Session(memory) as db:
        seal = script.logged(db, capture=True)["provenance_sha256"]
        monkeypatch.setattr(repo, "insert_levels", corrupt)
        with pytest.raises(ValueError, match="provenance"):
            script.logged(db, publish=seal)
        assert not repo.dataset_history(db, history.DATASET)
        monkeypatch.setattr(repo, "insert_levels", original)
        script.logged(db, publish=seal)
        attrs = db.scalar(select(Snapshot.attributes).where(Snapshot.snapshot_date == DAYS[0]))
        for change in (
            {"source_name": "csv"},
            {"item_key": "000922CNY020"},
            {"value": 201},
            {"attributes": {**attrs, "batch_id": 2_000}},
            {"attributes": {**attrs, "pit_verified": True}},
            {"attributes": {**attrs, "research_only": 1}},
            {"attributes": {**attrs, "price": {**attrs["price"], "close": "101"}}},
        ):
            db.execute(update(Snapshot).where(Snapshot.snapshot_date == DAYS[0]).values(**change))
            with pytest.raises(ValueError):
                history.verified_history(db, provenance_sha256=seal)
            db.rollback()


def test_validate_both_series_across_annual_boundaries(memory, monkeypatch):
    with Session(memory) as db:
        packets, _ = capture.receipts(db, DAYS, capture=True)
    for code, k, value in (
        (GROSS, "indexCode", "000922CNY020"),
        (GROSS, "indexNameCn", "中证红利"),
        (PRICE, "indexNameEnAll", "CSI 300 Index"),
        (GROSS, "consNumber", 300),
        (GROSS, "open", 201),
        (PRICE, "tradingVol", 101),
        (GROSS, "tradingValue", 11),
        (GROSS, "change", 0),
        (PRICE, "changePct", 1),
        (PRICE, "close", "100"),
    ):
        quote = packets[2022, code][1][0]
        original = quote[k]
        quote[k] = value
        with pytest.raises(ValueError):
            script.stage(DAYS, packets)
        quote[k] = original
    monkeypatch.setattr(script, "REVIEW", ())
    with pytest.raises(ValueError, match="exceptions"):
        script.stage(DAYS, packets)


def test_fixed_endpoint_and_bounded_error_envelope(monkeypatch):
    class Response:
        status_code = 500

        def iter_bytes(self, chunk_size):
            yield b"abcdef"
            pytest.fail("continued reading after the byte bound")

    @contextmanager
    def stream(method, url, **kwargs):
        assert method == "GET" and url == source.ENDPOINT
        assert not kwargs["trust_env"] and not kwargs["follow_redirects"]
        assert set(kwargs["params"]) == {"indexCode", "startDate", "endDate"}
        yield Response()

    monkeypatch.setattr(source.httpx, "stream", stream)
    monkeypatch.setattr(source, "MAX_BYTES", 4)
    req = dict(endpoint=source.ENDPOINT, indexCode=GROSS, startDate="20210118", endDate="20211231")
    packet = source.fetch(req)
    assert packet["truncated"] and packet["status"] == 500
    assert packet["body_base64"] == b64encode(b"abcde").decode()
    with pytest.raises(ValueError, match="unexpected"):
        source.fetch({**req, "indexCode": "000922CNY020"})


def test_frozen_supply_and_receipts_are_separate_from_csi300():
    assert history.DATASET not in supply.DATASET_SUPPLY_REGISTRY
    assert history.SESSIONS == 1440
    assert set(capture.BODY_SHA) == set(range(2021, 2027))
    hashes = {h for pair in capture.BODY_SHA.values() for h in pair}
    assert len(hashes) == 12 and all(len(bytes.fromhex(h)) == 32 for h in hashes)
    assert len(script.REVIEW) == 9


def test_interrupted_batch_completion_leaves_no_orphan_and_retry_works(memory, monkeypatch):
    finish = capture.RawDailyBarImportRepository.finish_batch

    def fail_success(self, db, batch, **counts):
        if counts["status"] == "success":
            assert db.scalar(select(RawVendorSnapshot.id)) is not None
            raise RuntimeError("interrupted before status update")
        finish(self, db, batch, **counts)

    with Session(memory) as db:
        monkeypatch.setattr(capture.RawDailyBarImportRepository, "finish_batch", fail_success)
        with pytest.raises(RuntimeError, match="interrupted"):
            script.logged(db, capture=True)
        assert db.scalar(select(RawVendorSnapshot.id)) is None
        failed = db.scalars(select(ImportBatch)).one()
        assert failed.status == "failed" and "raw_snapshot_refs" not in failed.request_params
        monkeypatch.setattr(capture.RawDailyBarImportRepository, "finish_batch", finish)
        assert script.logged(db, capture=True)["raw_inserted"] == 4


@pytest.mark.parametrize("marker", [".retiring-131", ".retiring-v3"])
def test_control_transition_blocks_before_connecting(monkeypatch, marker):
    monkeypatch.setattr(script, "settings", SimpleNamespace(metadata_db_path=Path(__file__)))
    monkeypatch.setattr(script, "create_engine", lambda *a, **kw: pytest.fail("opened control"))
    monkeypatch.setattr(Path, "exists", lambda path: path.name == marker)
    with pytest.raises(ValueError, match="transition"):
        script._calendar()


def test_read_only_control_opens_calendar_then_disconnects(memory, monkeypatch):
    disposed = []
    event.listen(memory, "engine_disposed", disposed.append)

    def connect(url, *, connect_args, hide_parameters):
        assert url.startswith("duckdb:///") and connect_args == {"read_only": True}
        assert hide_parameters
        return memory

    monkeypatch.setattr(script, "settings", SimpleNamespace(metadata_db_path=Path(__file__)))
    monkeypatch.setattr(script, "create_engine", connect)
    assert script._calendar() == DAYS
    assert disposed == [memory]
    disk = SimpleNamespace(engine=SimpleNamespace(url=make_url("duckdb:///never-open.duckdb")))
    session = SimpleNamespace(get_bind=lambda: disk)
    with pytest.raises(ValueError, match="isolated"):
        script.logged(session, capture=True)
    with pytest.raises(ValueError, match="isolated"):
        capture.receipts(session, DAYS, capture=True)


@pytest.fixture
def slot(memory, monkeypatch):
    # Exercise exclusive creation and a fresh open on each read without writing a test archive.
    path = Path("synthetic-csi-dividend.json.gz")
    data = {}
    original_exists, original_open = Path.exists, Path.open

    @contextmanager
    def reserve():
        assert "file" not in data
        stream = BytesIO()
        try:
            yield stream
        finally:
            data["file"] = stream.getvalue()

    def opened(p, mode="r", *args, **kwargs):
        if p != path:
            return original_open(p, mode, *args, **kwargs)
        assert mode in ("xb", "rb")
        return reserve() if mode == "xb" else BytesIO(data["file"])

    monkeypatch.setattr(archive, "PATH", path)
    monkeypatch.setattr(script, "_calendar", lambda: DAYS)
    monkeypatch.setattr(
        Path, "exists", lambda p: "file" in data if p == path else original_exists(p)
    )
    monkeypatch.setattr(Path, "open", opened)
    return data


def test_exclusive_archive_and_offline_replay_only_consume_verified_market(slot, monkeypatch):
    with pytest.raises(ValueError, match="audited"):
        script.run()
    first = script.run(capture=True)
    file_hash = first["receipt_sha256"]
    assert first["created_receipt"] and not first["persistent_market"]
    assert sha256(slot["file"]).hexdigest() == file_hash and len(slot["file"]) < archive.LIMIT
    doc = archive.read(archive.PATH, file_hash)
    assert len(doc["batches"]) == len(doc["snapshots"]) == 4
    assert len(doc["jobs"]) == 2 and "owner_token" not in str(doc)
    monkeypatch.setattr(source, "fetch", lambda *a: pytest.fail("network during replay"))
    monkeypatch.setattr(script, "logged", lambda *a, **kw: pytest.fail("offline job write"))
    assert not script.run(capture=True)["created_receipt"]
    assert script.run(sha256_hex=file_hash)["externally_pinned"]
    prices, gross = script.get_history(archive.PATH, file_hash)
    assert prices[DAYS[-1]] == 100 and gross[DAYS[-1]] == 201
    assert sha256(slot["file"]).hexdigest() == file_hash
    with pytest.raises(ValueError, match="file size or digest"):
        script.get_history(archive.PATH, "b" * 64)


def test_archive_validation_rejects_changed_calendar_raw_job_and_provenance(slot):
    pin = script.run(capture=True)["receipt_sha256"]
    original = slot["file"]
    for kind in ("calendar", "raw", "job", "seal"):
        slot["file"] = original
        doc = archive.read(archive.PATH, pin)
        if kind == "calendar":
            doc["calendar_sha256"] = "b" * 64
        elif kind == "raw":
            doc["snapshots"][0]["raw_payload"]["response"]["status"] = 503
        elif kind == "job":
            doc["jobs"][0]["status"] = "failed"
        else:
            doc["provenance_sha256"] = "a" * 64
        stream = BytesIO()
        other_pin = archive.write(stream, doc)
        slot["file"] = stream.getvalue()
        with pytest.raises(ValueError):
            script.get_history(archive.PATH, other_pin)


def test_failed_archive_is_auditable_and_never_overwritten(slot, monkeypatch):
    fetch = source.fetch
    monkeypatch.setattr(source, "fetch", lambda req: {**fetch(req), "status": 503})
    with pytest.raises(ValueError, match="revision"):
        script.run(capture=True)
    original = slot["file"]
    monkeypatch.setattr(source, "fetch", lambda req: pytest.fail("retried a failed receipt"))
    with pytest.raises(ValueError, match="failed"):
        script.run(capture=True)
    doc = history.decode(archive.gzip.decompress(original))["document"]
    assert doc["status"] == doc["batches"][0]["status"] == doc["jobs"][0]["status"] == "failed"
    assert doc["snapshots"][0]["raw_payload"]["response"]["status"] == 503
    assert slot["file"] == original
