import re
from dataclasses import replace
from datetime import date, timedelta

import pytest
from sqlalchemy import create_engine, text

from app.models.raw import ImportBatch, RawVendorSnapshot
from scripts.ingest import collect_main_board_history as study
from tests.test_collect_stock_fill_gaps import captured

FIRST = date(2025, 3, 7)
DAYS = [FIRST+timedelta(days=i) for i in range(60) if (FIRST+timedelta(days=i)).weekday() < 5]
AA, BB = "000001.SZ", "600000.SH"
VENDOR = study.writer.vendor


@pytest.fixture
def connection():
    engine = create_engine("duckdb:///:memory:")
    try:
        with engine.connect() as conn:
            with conn.begin():
                conn.execute(text("CREATE SCHEMA raw"))
                ImportBatch.__table__.create(conn)
                RawVendorSnapshot.__table__.create(conn)
                conn.execute(text("CREATE SCHEMA market"))
                conn.execute(text("""
                    CREATE TABLE market.trading_calendar AS
                    SELECT unnest(:days) trade_date,'SH' exchange, true is_open
                """), {"days": DAYS})
                conn.execute(text("""
                    INSERT INTO market.trading_calendar
                    SELECT trade_date, 'SZ', true FROM market.trading_calendar
                """))
            yield conn
    finally:
        engine.dispose()


def test_frozen_hashes_are_sha256():
    for value in (study.SHA256, study.KEYS, study.MISSING, study.RANGES):
        assert re.fullmatch("[0-9a-f]{64}", value)


def test_group_only_requested_sessions_and_partition_a_long_month_and_a_hole():
    keys = [(AA, d) for i, d in enumerate(DAYS) if i != 4]
    runs = study.ranges(keys, DAYS)
    assert runs[0].sessions == tuple(DAYS[:4])
    assert len(runs) == 3 and all((r.end-r.start).days <= 30 for r in runs)
    assert [(r.symbol, d) for r in runs for d in r.sessions] == keys
    assert study.ranges([], DAYS) == []
    for bad in (keys[::-1], keys*2, [(AA, FIRST+timedelta(days=1))], [("300001.SZ", FIRST)]):
        with pytest.raises(ValueError):
            study.ranges(bad, DAYS)


@pytest.mark.parametrize("sessions", [(), (FIRST,), (FIRST, FIRST, DAYS[1]), (DAYS[1], FIRST)])
def test_invalid_date_contract(sessions):
    with pytest.raises(ValueError):
        VENDOR.SessionRequest(AA, FIRST, DAYS[1], "d", sessions)


def response(request, dates):
    item = captured(request)
    return replace(item, rows=[[str(d), *item.rows[0][1:]] for d in dates])


def test_range_keeps_provider_identity_and_checks_exact_dates():
    request = study.ranges([(AA, d) for d in DAYS[:3]], DAYS)[0]
    plain = VENDOR.Request(AA, FIRST, DAYS[2], "d")
    assert request.parameters() == plain.parameters()
    assert response(request, DAYS[:3]).payload() == response(plain, DAYS[:3]).payload()
    assert VENDOR._usable(response(request, DAYS[:3]))
    for bad in (DAYS[:2], DAYS[:3][::-1], DAYS[:4], [FIRST, DAYS[2]]):
        assert not VENDOR._usable(response(request, bad))


def test_missing_date_is_a_failed_batch_without_rewriting_the_vendor_reply(connection, monkeypatch):
    group = study.ranges([(AA, d) for d in DAYS[:3]]+[(BB, FIRST)], DAYS)
    reached = []

    def collect(sdk, request):
        assert not connection.in_transaction()
        reached.append(request.symbol)
        return response(request, [FIRST, DAYS[2]])

    monkeypatch.setattr(VENDOR, "fetch", collect)
    records = study.writer.capture_group(connection, None, group)
    assert reached == [AA] and not records[0]["valid_response"]
    with connection.begin():
        result = connection.execute(text("""
            SELECT b.status,b.accepted_count,b.rejected_count,v.row_hash,
                   json_extract_string(v.raw_payload, '$.error_code')
            FROM raw.import_batch b JOIN raw.vendor_snapshot v ON v.batch_id=b.id
        """)).one()
        assert tuple(result) == ("failed", 0, 2, records[0]["sha256"], "0")


def test_disjoint_ranges_cannot_overlap_a_stored_interval(connection, monkeypatch):
    key = [(AA, d) for d in DAYS[:3]]
    group = study.ranges(key, DAYS)
    monkeypatch.setattr(VENDOR, "fetch", lambda sdk, request: response(request, request.sessions))
    assert study.writer.capture_group(connection, None, group)[0]["valid_response"]
    monkeypatch.setattr(VENDOR, "fetch", lambda *_: pytest.fail("duplicate request"))
    with pytest.raises(ValueError, match="overlapping"):
        study.writer.capture_group(connection, None, study.ranges(key[1:], DAYS))
    repeated = study.ranges([(BB, FIRST)], DAYS)
    with pytest.raises(ValueError, match="overlap in group"):
        study.writer.capture_group(connection, None, repeated*2)


def test_inconsistent_exchange_calendar_fails_before_any_request(connection, monkeypatch):
    group = study.ranges([(AA, d) for d in DAYS[:3]], DAYS)
    monkeypatch.setattr(VENDOR, "fetch", lambda *_: pytest.fail("calendar drift"))
    with connection.begin():
        connection.execute(text("""
            DELETE FROM market.trading_calendar WHERE exchange='SZ' AND trade_date=:day
        """), {"day": DAYS[1]})
    with pytest.raises(ValueError, match="exchange sessions"):
        study.writer.capture_group(connection, None, group)


def test_scope_does_not_expand_and_repeats_have_no_work():
    base = dict(
        quotes_sha256="quotes", market_sha256="market", replay_sha256="frozen", release="v1",
        status_sha256="status", version="v1", research_only=True, ex_post=True, pit_verified=False,
        tradability_verified=False, survivorship_bias_resolved=False,
        as_of="2026-12-28T19:52:47+00:00",
    )
    frozen = {(AA, d) for d in DAYS}
    assert not study.plan(base, base, frozen, [], DAYS)
    pending = sorted(frozen)[::2]
    groups = study.plan(base, base, frozen, pending, DAYS)
    assert all(len(g) <= 8 for g in groups)
    assert [r.start for g in groups for r in g] == [t for _, t in pending]
    with pytest.raises(ValueError):
        study.plan(base, base, frozen, [(BB, FIRST)], DAYS)
    with pytest.raises(ValueError):
        study.plan(base, base | {"pit_verified": True}, frozen, [], DAYS)


@pytest.mark.parametrize("mode", ["readonly", "complete", "interrupted", "success"])
def test_runner_preserves_archive_and_does_not_open_provider_without_work(monkeypatch, mode):
    calls = []
    anchor, pending = {"as_of": "2026-12-25T00:00:00+00:00"}, [(AA, FIRST)]
    monkeypatch.setattr(study.Path, "read_bytes", lambda *_: b"sample")
    monkeypatch.setattr(study.recent.risk, "read_archive", lambda *_: anchor)
    monkeypatch.setattr(study.audit, "path", lambda: None)
    monkeypatch.setattr(study.audit.carry, "verify_status", lambda: DAYS)
    monkeypatch.setattr(study, "historical", lambda *_: calls.append("history") or set(pending))
    monkeypatch.setattr(study, "import_module", lambda *_: calls.append("provider"))
    monkeypatch.setattr(study, "plan", lambda a, b, c, d, e: d)
    monkeypatch.setattr(
        study, "observe",
        lambda: (anchor, [] if mode == "complete" or "write" in calls else pending),
    )

    def write(*args):
        calls.append("write")
        if mode == "interrupted":
            raise RuntimeError("service")

    monkeypatch.setattr(study, "append_sessions", write)
    if mode == "interrupted":
        with pytest.raises(RuntimeError, match="service"):
            study.run(collect=True)
    else:
        assert study.run(collect=mode != "readonly") == anchor
    assert calls == (
        ["history"] if mode in ("complete", "readonly")
        else ["history", "provider", "write", "history"]
    )


@pytest.mark.parametrize("key,value", [
    ("date", None), ("open", ""), ("volume", "NaN"), ("amount", "0"),
    ("preclose", "Infinity"), ("low", "9.99"), ("high", "8.5"),
    ("tradestatus", "?"), ("isST", None),
])
def test_malformed_market_record_preserved_as_failed(connection, monkeypatch, key, value):
    group = study.ranges([(AA, FIRST)], DAYS)
    item = captured(group[0])
    item.rows[0][item.fields.index(key)] = value
    monkeypatch.setattr(VENDOR, "fetch", lambda *_: item)
    rows = study.writer.capture_group(connection, None, group)
    assert len(rows) == 1 and not rows[0]["valid_response"]
    with connection.begin():
        assert connection.scalar(text("SELECT status FROM raw.import_batch")) == "failed"
        study.writer.preflight_sessions(connection, group)


def test_real_price_or_status_difference_is_valid_evidence():
    request = study.ranges([(AA, FIRST)], DAYS)[0]
    bar = captured(request)
    bar.rows[0][bar.fields.index("preclose")] = "100.20"
    assert VENDOR._usable(bar)
    bar.rows[0][bar.fields.index("isST")] = "1"
    assert VENDOR._usable(bar)
    bar.rows[0][bar.fields.index("tradestatus")] = "0"
    bar.rows[0][bar.fields.index("open")] = ""
    assert VENDOR._usable(bar)


def test_eof_stops_immediately_and_closes_connection(monkeypatch):
    chunks = iter([b"partial", b""])
    monkeypatch.setattr(study.socket.socket, "recv", lambda *_: next(chunks))
    with study.EvidenceSocket() as stream:
        assert stream.recv(8192) == b"partial"
        with pytest.raises(ConnectionError, match="closed"):
            stream.recv(8192)
        assert stream.fileno() == -1


@pytest.mark.parametrize("fail", [True, False])
def test_bounded_provider_sessions_restore_and_never_skip_groups(monkeypatch, fail):
    obj = study.SimpleNamespace
    net = obj(socket=study.socket, context=obj())
    sdk = obj(util=obj(socketutil=net))
    tasks, handles = [], []

    def append(batch, provider):
        assert net.socket.socket == study.EvidenceSocket and provider is sdk
        assert getattr(net.context, "default_socket", None) is None
        tasks.append(batch)
        s = net.socket.socket(net.socket.AF_INET, net.socket.SOCK_STREAM)
        net.context.default_socket = s
        handles.append(s)
        if fail and len(tasks) == 2:
            raise RuntimeError("stop")

    monkeypatch.setattr(study.writer, "_append_groups", append)
    if fail:
        with pytest.raises(RuntimeError, match="stop"):
            study.append_sessions(range(130), sdk)
    else:
        study.append_sessions(range(130), sdk)
    assert [len(g) for g in tasks] == ([64, 64] if fail else [64, 64, 2])
    assert [i for g in tasks for i in g] == list(range(128 if fail else 130))
    assert net.socket is study.socket and net.context.default_socket is None
    assert all(s.fileno() == -1 for s in handles)
    net.context.default_socket = object()
    with pytest.raises(RuntimeError, match="dedicated"):
        study.append_sessions([1], sdk)
