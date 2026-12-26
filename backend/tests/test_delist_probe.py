import json
import sys
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from http.client import IncompleteRead
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from app.data_sources import delist_probe as source
from app.database.base import Base
from app.models.raw import ImportBatch, RawVendorSnapshot
from app.repositories.raw.delist_probe import window_evidence
from app.services import delist_audit, delist_probe as probe
from app.services.delist_audit import audit_lists, reconcile
from app.utils.duckdb_write_lock import DuckDbWriteLockTimeout, duckdb_write_lock
from scripts.ingest import probe_delist_history as cli
from scripts.ingest.collect_baostock_execution_evidence import (
    DAILY_FIELDS,
    Capture,
    Request,
    store,
)

SYMBOL = "002089.SZ"
START, END = probe.WINDOWS[SYMBOL]
DAY = date(2024, 4, 17)
REQ = source.history_request("daily", SYMBOL, START, END)
ITEM = [SYMBOL, "20240417", "0.24", "0.26", "0.23", "0.24", "0.24", "2.13", "0.051"]
GOOD = {"fields": REQ["fields"].split(","), "items": [ITEM]}


def _create_raw(engine):
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE SCHEMA raw")
        Base.metadata.create_all(conn, tables=[ImportBatch.__table__, RawVendorSnapshot.__table__])


@pytest.fixture
def db():
    engine = create_engine("duckdb:///:memory:")
    try:
        _create_raw(engine)
        with Session(engine) as session:
            yield session
    finally:
        engine.dispose()


def _save(db, monkeypatch, response):
    monkeypatch.setattr(probe, "fetch_history", lambda *args: response)
    return probe.persist(db, [probe.capture("test", REQ)])[0]


def _bao(db):
    rows = [
        [
            "2024-04-17",
            "sz.002089",
            "0.24",
            "0.26",
            "0.23",
            "0.24",
            "0.24",
            "213",
            "51.12",
            "3",
            "1",
            "0",
        ],
        ["2024-04-18", "sz.002089", "0.24", "0.24", "0.24", "0.24", "0.24", "", "", "3", "0", "0"],
    ]
    return store(
        db,
        Capture(
            Request(SYMBOL, START, END, "d"),
            datetime.now(UTC),
            DAILY_FIELDS.split(","),
            rows,
            "0",
            "",
        ),
    )


def test_uses_exact_receipt_across_failure_recovery_and_replay(db, monkeypatch):
    _bao(db)
    first = _save(db, monkeypatch, GOOD)
    failure = _save(db, monkeypatch, {"error": "URLError"})
    assert failure != first
    assert _save(db, monkeypatch, GOOD) == first
    assert db.scalar(select(func.count()).select_from(ImportBatch)) == 3
    assert db.scalar(select(func.count()).select_from(RawVendorSnapshot)) == 3
    failed = probe.compare(db, (failure,))[SYMBOL]
    assert failed["daily"]["status"] == "failed"
    assert failed["comparison"] == {"status": "insufficient_evidence"}
    result = probe.compare(db, (first,))[SYMBOL]
    assert result == probe.compare(db)[SYMBOL]
    assert result["daily"]["failure_ids"] == [failure]
    assert result["baostock"]["last_observed_trade"] == DAY
    assert result["comparison"] == {
        "status": "compared",
        "common": 1,
        "different_ohlc": [],
        "different_shares": [],
        "different_pre_close": [],
        "max_amount_delta_yuan": Decimal("0.12"),
        "bao_only": [],
        "tushare_only": [],
    }
    changed = {**GOOD, "items": [[*ITEM[:5], "0.25", "0.24", "2.14", "0.051"]]}
    second = _save(db, monkeypatch, changed)
    assert second != first
    comparison = probe.compare(db)[SYMBOL]["comparison"]
    assert comparison["different_ohlc"] == comparison["different_shares"] == [DAY]
    assert probe.compare(db, (first,))[SYMBOL]["comparison"]["different_ohlc"] == []


def test_empty_is_not_verified_or_a_trading_day(db, monkeypatch):
    _bao(db)
    _save(db, monkeypatch, {**GOOD, "items": []})
    report = probe.compare(db)[SYMBOL]
    assert report["daily"]["status"] == "empty"
    assert report["comparison"]["status"] == "insufficient_evidence"


@pytest.mark.parametrize(
    "pos,value",
    [
        (0, "600000.SH"),
        (1, "20240501"),
        (2, "NaN"),
        (3, "0.01"),
        (7, "0"),
        (8, "0"),
        (7, "0.0001"),
        (8, "Infinity"),
    ],
)
def test_bad_daily_rows_do_not_enter_comparison(pos, value):
    row = ITEM.copy()
    row[pos] = value
    with pytest.raises(ValueError):
        probe.records(REQ, {**GOOD, "items": [row]})


def test_band_and_request_limits():
    for down, up in [("0", "1"), ("1", "-1"), (None, "1"), ("1", "NaN")]:
        assert not probe._complete_band({"down_limit": down, "up_limit": up})
    assert probe._complete_band({"down_limit": "1", "up_limit": "2"})
    with pytest.raises(ValueError):
        source.history_request("daily", SYMBOL, date(2023, 1, 1), END)
    with pytest.raises(ValueError):
        probe.records(REQ, {**GOOD, "items": [ITEM, ITEM]})


def test_records_row_bound_is_explicit_for_long_windows():
    long_req = {
        "api_name": "daily",
        "params": {"ts_code": SYMBOL, "start_date": "20220101", "end_date": "20241231"},
        "fields": REQ["fields"],
    }
    items = [
        [SYMBOL, (date(2022, 1, 4) + timedelta(days=i)).strftime("%Y%m%d"), *ITEM[2:]]
        for i in range(129)
    ]
    response = {"fields": long_req["fields"].split(","), "items": items}
    with pytest.raises(ValueError, match="invalid row count"):
        probe.records(long_req, response)
    assert len(probe.records(long_req, response, max_rows=512)) == 129


def test_partial_http_read_does_not_discard_previous_observations(db, monkeypatch):
    class BrokenStream(BytesIO):
        def read(self, *args):
            raise IncompleteRead(b"secret")

    replies = iter(
        [
            BytesIO(b'{"code":0,"data":{"fields":["ok"],"items":[]}}'),
            BrokenStream(),
            BytesIO(b'{"code":40203,"msg":"secret"}'),
        ]
    )
    opener = SimpleNamespace(open=lambda *args, **kw: next(replies))
    monkeypatch.setattr(source, "build_opener", lambda *args: opener)
    first = _save(db, monkeypatch, GOOD)
    monkeypatch.setattr(probe, "fetch_history", source.fetch_history)
    captured = [probe.capture("secret", REQ) for _ in range(3)]
    assert [c["error"] for c in captured] == [
        "malformed_response",
        "IncompleteRead",
        "provider_rejected",
    ]
    assert "secret" not in str(captured)
    ids = probe.persist(db, captured)
    assert first not in ids
    assert probe.compare(db)[SYMBOL]["daily"]["snapshot_id"] == first


def test_invalid_snapshot_hash_blocks_read(db, monkeypatch):
    key = _save(db, monkeypatch, GOOD)
    db.get(RawVendorSnapshot, key).row_hash = "bad"
    with pytest.raises(ValueError, match="unverified"):
        probe.compare(db)


def test_sql_selects_only_paired_windows_and_successful_daily_bao(db, monkeypatch):
    valid = _save(db, monkeypatch, GOOD)
    bao = _bao(db)["snapshot_id"]
    other = "600695.SH"
    wrong_start = START + timedelta(days=1)
    for symbol, start, end in [
        (other, START, END),
        (SYMBOL, *probe.WINDOWS[other]),
        (SYMBOL, wrong_start, END),
        (SYMBOL, START, END - timedelta(days=1)),
    ]:
        req = source.history_request("daily", symbol, start, end)
        probe.persist(db, [probe.capture("test", req)])
    for request, error in [
        (Request(other, START, END, "d"), "0"),
        (Request(SYMBOL, wrong_start, END, "d"), "0"),
        (Request(SYMBOL, START, END, "d"), "network_error"),
    ]:
        store(db, Capture(request, datetime.now(UTC), DAILY_FIELDS.split(","), [], error, ""))
    assert window_evidence(db, {}) == []
    assert [s.id for s, _ in window_evidence(db, probe.WINDOWS)] == [bao, valid]


def test_bad_date_and_unmatched_current_receipts_block_fallback(db, monkeypatch):
    key = _save(db, monkeypatch, GOOD)
    with pytest.raises(ValueError, match="unmatched collection receipts"):
        probe.compare(db, (key + 1,))
    db.get(RawVendorSnapshot, key).snapshot_date = DAY
    with pytest.raises(ValueError, match="inconsistent Tushare request"):
        probe.compare(db)


@pytest.fixture
def pilot(db, monkeypatch):
    events = []
    locked = False
    engine = db.get_bind()

    @contextmanager
    def lock(*args, **kwargs):
        nonlocal locked
        assert not locked
        events.append("lock")
        locked = True
        try:
            yield
        finally:
            locked = False
            events.append("unlock")

    def connect(url, *, connect_args):
        assert locked is not connect_args["read_only"]
        events.append("write" if locked else "read")
        return engine

    def fetch(request, token):
        assert not locked
        events.append(request["api_name"])
        if request["api_name"] == "stock_st":
            return {"error": "provider_rejected"}
        return {"fields": request["fields"].split(","), "items": []}

    def sleep(seconds):
        assert not locked
        events.append("sleep")

    config = SimpleNamespace(metadata_db_path=__file__, tushare_token="test")
    monkeypatch.setattr(cli, "settings", config)
    monkeypatch.setattr(cli, "duckdb_write_lock", lock)
    monkeypatch.setattr(cli, "create_engine", connect)
    monkeypatch.setattr(engine, "dispose", lambda: events.append("dispose"))
    monkeypatch.setattr(cli, "sleep", sleep)
    monkeypatch.setattr(probe, "fetch_history", fetch)
    monkeypatch.setattr(sys, "argv", ["probe", "--collect"])
    return events


def test_locks_only_one_symbol_and_compares_read_only(pilot, capsys):
    assert cli.main() == 1
    ids, report = map(json.loads, capsys.readouterr().out.splitlines())
    assert len(set(ids["receipts"])) == 16
    assert report["windows"][SYMBOL]["stock_st"]["status"] == "failed"
    assert pilot.count("sleep") == 15
    assert [e for e in pilot if e != "sleep"] == [
        *([*source.FIELDS, "lock", "write", "dispose", "unlock"] * 4),
        "read",
        "dispose",
    ]
    pilot.clear()
    sys.argv.extend(["--symbol", SYMBOL, "--endpoint", "daily"])
    assert cli.main() == 0
    single, report = map(json.loads, capsys.readouterr().out.splitlines())
    assert single["receipts"] == ids["receipts"][:1]
    assert set(report["windows"]) == set(probe.WINDOWS)
    assert pilot == ["daily", "lock", "write", "dispose", "unlock", "read", "dispose"]
    pilot.clear()
    sys.argv[:] = ["probe"]
    assert cli.main() == 0
    assert pilot == ["read", "dispose"]


def test_interrupted_write_rolls_back_one_symbol_and_replays_safely(db, pilot, monkeypatch, capsys):
    def interrupt(session, captures):
        if captures[0]["payload"]["request"]["params"]["ts_code"] != SYMBOL:
            probe.persist(session, captures[:1])
            raise RuntimeError("interrupted")
        return probe.persist(session, captures)

    monkeypatch.setattr(cli, "persist", interrupt)
    with pytest.raises(RuntimeError, match="interrupted"):
        cli.main()
    committed = json.loads(capsys.readouterr().out)["receipts"]
    assert len(committed) == 4
    assert pilot[-2:] == ["dispose", "unlock"]
    assert "read" not in pilot
    by_id = select(RawVendorSnapshot.id).order_by(RawVendorSnapshot.id)
    assert db.scalars(by_id).all() == committed
    assert db.scalar(select(func.count()).select_from(ImportBatch)) == 4
    db.rollback()
    monkeypatch.setattr(cli, "persist", probe.persist)
    assert cli.main() == 1
    replay = json.loads(capsys.readouterr().out.splitlines()[0])["receipts"]
    assert replay[:4] == committed
    assert db.scalar(select(func.count()).select_from(RawVendorSnapshot)) == 16
    assert db.scalar(select(func.count()).select_from(ImportBatch)) == 16


def test_file_lock_timeout_then_collect_and_reopen_read_only(tmp_path, monkeypatch, capsys):
    with TemporaryDirectory(dir=tmp_path) as directory:
        path = Path(directory) / "pilot.duckdb"
        lock = path.parent / "duckdb_write.lock"
        engine = create_engine(f"duckdb:///{path.as_posix()}")
        try:
            _create_raw(engine)
        finally:
            engine.dispose()
        config = SimpleNamespace(metadata_db_path=path, tushare_token="test")
        monkeypatch.setattr(cli, "settings", config)
        monkeypatch.setattr(probe, "fetch_history", lambda *args: GOOD)
        monkeypatch.setattr(
            sys, "argv", ["probe", "--collect", "--symbol", SYMBOL, "--endpoint", "daily"]
        )
        with duckdb_write_lock(lock), monkeypatch.context() as patch:
            patch.setattr(
                cli, "duckdb_write_lock", lambda p, **kw: duckdb_write_lock(p, timeout_seconds=0)
            )
            with pytest.raises(DuckDbWriteLockTimeout):
                cli.main()
            assert not capsys.readouterr().out
        with cli._session(path, read_only=True) as db:
            assert db.scalar(select(func.count()).select_from(RawVendorSnapshot)) == 0
        assert cli.main() == 0
        ids, report = map(json.loads, capsys.readouterr().out.splitlines())
        assert ids["receipts"] == [report["windows"][SYMBOL]["daily"]["snapshot_id"]]
        sys.argv[:] = ["probe"]
        assert cli.main() == 0
        assert json.loads(capsys.readouterr().out) == report


def test_no_inference_from_suspension_ambiguous_code_or_bad_date():
    def candidate(symbol):
        return {
            "ts_code": symbol,
            "list_date": "20000101",
            "delist_date": "20240418",
            "name": "later name",
        }

    rows = [candidate(s) for s in ("600555.SH", SYMBOL, "833874.BJ", "T600018.SH")]
    rows.append({**candidate("600001.SH"), "list_date": "not a date"})
    sh = [{"公司代码": "600555", "上市日期": "2000-01-01", "暂停上市日期": "2024-04-18"}]
    sz = [{"证券代码": "002089", "上市日期": "2000-01-01", "终止上市日期": "2024-04-18"}]
    result = reconcile(rows, sh, sz)
    assert [r["review"] for r in result] == [
        "sh_requires_delisting_notice",
        "sz_dates_agree",
        "verify_board_and_code_history",
        "identity_review",
        "invalid_dates",
    ]
    assert "termination_date" not in result[0]
    assert reconcile(rows, sh, sz * 2)[1]["review"] == "missing_or_ambiguous_exchange_match"
    assert reconcile(rows * 2, sh, sz)[1]["review"] == "identity_review"


def test_rejects_unavailable_list_evidence(db):
    with pytest.raises(ValueError, match="three distinct"):
        audit_lists(db)


def test_list_source_binding_and_ambiguous_exchange_matches(monkeypatch):
    now = datetime.now(UTC)
    sh = [
        {"公司代码": "600695", "上市日期": d, "暂停上市日期": "2022-06-15"}
        for d in ("1993-11-22", "1993-12-15")
    ]
    ts = [
        {
            "ts_code": "600695.SH",
            "list_date": "19931122",
            "delist_date": "20220614",
            "name": "later name",
        }
    ]
    sz = [{"证券代码": "002089", "上市日期": "2000-01-01", "终止上市日期": "2024-04-18"}]
    pairs = []
    for i, (exchange, rows) in enumerate([(None, ts), ("SH", sh), ("SZ", sz)], 1):
        raw = {"exchange": exchange, "source": "akshare" if exchange else "tushare", "rows": rows}
        common = dict(
            source_name="akshare_exchange" if exchange else "tushare", dataset="delist_evidence"
        )
        params = {
            "exchange": exchange,
            "response_sha256": probe.digest(raw),
            "endpoint": f"stock_info_{exchange.lower()}_delist" if exchange else "stock_basic",
            "date_semantics": "suspension_date" if exchange == "SH" else "delist_date",
            "observed_at_utc": now.isoformat(),
            "publication_scope": "raw_only",
        }
        snap = SimpleNamespace(
            id=i,
            batch_id=i,
            snapshot_date=now.date(),
            row_hash=probe.digest(raw),
            raw_payload={**raw, "observed_at_utc": now.isoformat()},
            **common,
        )
        batch = SimpleNamespace(
            id=i,
            request_params=params,
            finished_at=now,
            status="success",
            row_count=len(rows),
            accepted_count=len(rows),
            rejected_count=0,
            **common,
        )
        pairs.append((snap, batch))
    monkeypatch.setattr(delist_audit, "evidence", lambda *args, **kwargs: pairs)
    report = audit_lists(None, (1, 2, 3), details=True)
    assert report["rows"][0]["exchange_candidates"] == sh
    assert not report["pit_verified"]
    with pytest.raises(ValueError, match="semantics"):
        audit_lists(None, (1, 3, 2))
    pairs[1][1].request_params["date_semantics"] = "delist_date"
    with pytest.raises(ValueError, match="semantics"):
        audit_lists(None, (1, 2, 3))
