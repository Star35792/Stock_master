"""Disclosure comparisons must never turn ex-post outcomes into dated proposals."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal, localcontext
from types import SimpleNamespace as Item

import pytest

from app.data_sources import annual_cash_history as source
from scripts.ingest import (
    annual_cash_comparison as audit,
    annual_evidence as store,
    collect_annual_cash_history as collect,
)

KEY = ("600519.SH", 2024)


def _row(**kw):
    row = dict(
        SECURITY_CODE="600519", SECUCODE="600519.SH", REPORT_DATE="2024-12-31 00:00:00",
        BONUS_IT_RATIO=None, PRETAX_BONUS_RMB="276.73", ASSIGN_PROGRESS="实施分配",
        IMPL_PLAN_PROFILE="10派276.73元(含税)", PLAN_NOTICE_DATE="2025-04-03",
        PUBLISH_DATE="2025-04-04", NOTICE_DATE="2025-06-20",
        EQUITY_RECORD_DATE="2025-06-25", EX_DIVIDEND_DATE="2025-06-26",
    )
    return dict(row, **kw)


def _history(*rows, kind="native"):
    return {KEY[0]: (kind, 7, "e"*64, rows)}


def _response(**updates):
    result = dict(pages=1, count=1, data=[_row()])
    return json.dumps(dict(code=0, success=True, result=dict(result, **updates)))


def test_only_exact_report_and_each_printed_amount_once():
    rows = _history(_row(), _row(REPORT_DATE="2024-09-30", PRETAX_BONUS_RMB="238.82"))
    original = Decimal("27.624")
    check = audit.compare(KEY, original, rows)
    assert check["proposal"] == original and check["status"] == "changed"
    assert [x["dps"] for x in check["records"]] == [Decimal("27.673")]
    assert audit._history(KEY, rows)["status"] == "current_amount_only"
    assert audit.compare(KEY, Decimal("27.673"), rows)["status"] == "same"
    assert check["records"][0]["vendor_dates"]["PUBLISH_DATE"] == "2025-04-04"
    with localcontext() as ctx:
        ctx.prec = 3
        assert audit.compare(KEY, Decimal("27.7"), rows)["status"] == "changed"


def test_legacy_clocks_keep_their_source_labels():
    obj = _row()
    legacy = {alias: obj[k] for k, alias in audit.LEGACY.items()}
    legacy.update({"业绩披露日期": "2025-04-04", "预案公告日": None})
    rows = _history(legacy, kind="legacy")
    check = audit.compare(KEY, Decimal("27.673"), rows)
    assert check["status"] == "same"
    assert check["records"][0]["vendor_dates"] == {"业绩披露日期": "2025-04-04", "预案公告日": None}
    del legacy["预案公告日"]
    with pytest.raises(ValueError, match="projection"):
        audit.compare(KEY, Decimal(0), rows)


@pytest.mark.parametrize(("rows", "status"), [
    ({}, "missing_history"), (_history(_row(REPORT_DATE="2024-06-30")), "missing_period"),
    (_history(_row(), _row()), "multiple_versions"),
    (_history(_row(PRETAX_BONUS_RMB=None)), "not_comparable"),
    (_history(_row(ASSIGN_PROGRESS="董事会预案")), "not_comparable"),
    (_history(_row(EX_DIVIDEND_DATE="2025-01-01")), "invalid_execution_dates"),
    (_history(_row(EX_DIVIDEND_DATE="2025-06-25")), "invalid_execution_dates"),
    (_history(_row(
        EX_DIVIDEND_DATE="2023-06-02", EQUITY_RECORD_DATE="2023-06-01",
    )), "invalid_execution_dates"),
    (_history(_row(BONUS_IT_RATIO=1)), "concurrent_stock_distribution"),
])
def test_missing_is_not_zero_and_later_events_do_not_filter_proposals(rows, status):
    report = audit.reconcile({KEY: {"proposal": Decimal(0), "pages": [1]}}, rows)
    assert not report["pit_verified"] and not report["signal_input"]
    assert report["status"] == {status: 1} and report["comparisons"][0]["filing"]["pages"] == [1]


@pytest.mark.parametrize("invalid", [None, False, 0, -1, Decimal("NaN"), Decimal("Infinity")])
def test_require_printed_decimal(invalid):
    with pytest.raises(ValueError, match="explicit"):
        audit.compare(KEY, invalid, {})


@pytest.mark.parametrize("invalid", ["nan", "1e4", "0.0%", -1, False, ""])
def test_reject_ambiguous_native_amount(invalid):
    with pytest.raises(ValueError):
        audit.compare(KEY, Decimal(0), _history(_row(PRETAX_BONUS_RMB=invalid)))


@pytest.mark.parametrize("changes", [
    {"pages": 2}, {"count": 0}, {"pages": True}, {"data": []},
    {"data": [_row(SECURITY_CODE="600000")]}, {"data": [_row(SECUCODE="600519.SZ")]},
])
def test_no_partial_pages_or_foreign_symbols(changes):
    with pytest.raises(ValueError):
        source.envelope(KEY[0], _response(**changes))


def test_exact_raw_numbers_and_no_duplicate_versions():
    raw = _response().replace('"276.73"', '276.7312345')
    with pytest.raises(ValueError):
        source.envelope(KEY[0], raw.replace('"code": 0', '"code": 0, "code": 0'))
    q = collect.request(KEY[0])
    c = store.Capture(q, datetime(2026, 1, 2, tzinfo=UTC), raw, 1)
    lost = replace(c, raw="", error="transport_error", count=0)
    receipts, failed = collect._verify([KEY[0]], {}, {11: lost, 12: c})
    assert receipts[KEY[0]][3][0]["PRETAX_BONUS_RMB"] == Decimal("276.7312345")
    assert failed == {11: "transport_error"}
    with pytest.raises(ValueError, match="duplicate"):
        collect._verify([KEY[0]], receipts, {13: c})
    with pytest.raises(ValueError, match="foreign"):
        collect._verify([KEY[0]], {}, {12: replace(c, request=replace(q, kind="unrelated"))})


def test_offline_cache_and_dry_run_do_not_call_network(monkeypatch):
    proof = {"missing": []}
    monkeypatch.setattr(collect, "load", lambda **kw: (None, None, proof))
    monkeypatch.setattr(source, "fetch", lambda *_: pytest.fail("unexpected call"))
    assert collect.collect(persist=True) == proof
    proof["missing"] = [KEY[0]]
    assert collect.collect() == proof
    proof.update(remaining_batches=3, remaining_bytes=499_999)
    with pytest.raises(ValueError, match="budget"):
        collect.collect(persist=True)
    for limit in (0, True, 139):
        with pytest.raises(ValueError):
            collect.collect(limit=limit)


def test_legacy_snapshot_hash_and_universe_bound():
    content = dict(symbol=KEY[0], endpoint="stock_fhps_detail_em", rows=[{"报告期": "2024-12-31"}])
    meta = dict(
        observed_at_utc="2026-12-20T00:00:00+00:00", source_version="1.0", pit_verified=False,
    )
    scope = dict(source_name="eastmoney_via_akshare", dataset="corporate_action_evidence")
    snap = Item(
        raw_payload=dict(content, **meta), row_hash=store.digest(content), batch_id=7,
        snapshot_date=date(2026, 12, 20), **scope,
    )
    batch = Item(
        **scope, id=7, source_type="akshare", status="success",
        row_count=1, accepted_count=1, rejected_count=0,
        request_params=dict(
            **meta, symbol=KEY[0], endpoint=content["endpoint"], response_sha256=snap.row_hash,
            publication_scope="raw_only", unchanged=False,
        ),
    )
    db = Item(scalars=lambda q: [snap], get=lambda cls, n: batch if n == 7 else None)
    assert collect._legacy(db, (KEY[0],))[KEY[0]][1] == 7
    for obj, field, bad in (
        (snap, "batch_id", 8), (batch, "dataset", "other"), (batch, "status", "failed"),
        (batch, "accepted_count", 0), (batch, "rejected_count", 1),
        (snap, "snapshot_date", date(2025, 12, 1)),
    ):
        good = getattr(obj, field)
        setattr(obj, field, bad)
        with pytest.raises(ValueError, match="legacy"):
            collect._legacy(db, (KEY[0],))
        setattr(obj, field, good)
    for field in ("response_sha256", "symbol", "endpoint", "pit_verified", "observed_at_utc"):
        good = batch.request_params.pop(field)
        with pytest.raises(ValueError, match="legacy"):
            collect._legacy(db, (KEY[0],))
        batch.request_params[field] = good
    snap.raw_payload["rows"] = []
    with pytest.raises(ValueError, match="legacy"):
        collect._legacy(db, (KEY[0],))
    with pytest.raises(ValueError):
        source.params("600519.SH()")
