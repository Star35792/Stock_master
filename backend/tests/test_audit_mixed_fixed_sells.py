"""Only in-process synthetic capture references, never a live connection."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from hashlib import sha256
from types import SimpleNamespace

import pytest

from app.models.raw import ImportBatch, RawVendorSnapshot
from scripts.research import audit_mixed_fixed_sells as audit


def _schedule():
    # Default before the first touch. Later bars at the trigger do not exceed it.
    return audit._ends(audit.CASES[0].day), [(10, 10, 10, 10, 100, 1000)]*48


def test_scope_and_archive_examples_reject_changed_condition(monkeypatch):
    audit._check_scope()
    a, b = audit.CASES
    monkeypatch.setattr(audit, "CASES", (replace(a, shares=800), b))
    with pytest.raises(ValueError, match="examples"):
        audit._check_scope()
    changed = (*a.market[:-1], a.market[-1]+1)
    monkeypatch.setattr(audit, "CASES", (replace(a, market=changed), b))
    with pytest.raises(ValueError, match="examples"):
        audit._check_scope()
    monkeypatch.setattr(audit, "CASES", (replace(a, anchor=D("7.84")), b))
    with pytest.raises(ValueError, match="threshold"):
        audit._check_scope()


def test_same_bucket_high_and_later_equality_do_not_prove_strict_recovery():
    ends, bars = _schedule()
    bars[3] = (10, 11, 9, 9, 100, 1000)
    bars[4:] = [(9, 9, 8, 9, 100, 900)]*44
    inclusive = audit._timing(ends, bars, D(9), inclusive=True)
    strict = audit._timing(ends, bars, D(9), inclusive=False)
    assert inclusive["first"]["end"] == "09:50" and not inclusive["later_strict"]
    assert strict["first"]["end"] == "09:55" and not strict["later_strict"]
    assert inclusive["touch_buckets"] == strict["touch_buckets"]+1
    assert audit._timing(ends, bars, D(8), inclusive=False)["first"] is None


def test_lunch_is_never_an_intervening_trading_bucket():
    ends, bars = _schedule()
    bars[23] = (10, 10, 8, 9, 100, 900)
    r = audit._timing(ends, bars, D(9), inclusive=True)
    assert r["first"]["end"] == "11:30"
    assert r["adjacent_regular"] and r["first_later"]["start"] == "13:00"
    assert r["first_later"]["end"] == "13:05" and r["first_after_gap"]["end"] == "13:10"
    assert r["later_regular_same_session"] == 0 and r["later_regular_after_lunch"] == 23
    assert r["after_one_intervening_bucket"] == 22 and r["closing_boundary"]


def test_open_and_close_boundaries_never_count_as_regular_recovery():
    ends, bars = _schedule()
    bars[0] = (10, 10, 8, 9, 100, 900)
    bars[1:47] = [(9, 9, 8, 9, 100, 900)]*46
    r = audit._timing(ends, bars, D(9), inclusive=True)
    assert r["first"]["auction_boundary"] and r["first_later"]["auction_boundary"]
    assert r["closing_boundary"] and r["later_strict"] == 1 and not r["later_regular"]
    assert r["first_later"]["start"] == "14:55"
    bars[-1] = (10, 10, 7, 8, 100, 900)
    last = audit._timing(ends, bars, D(7), inclusive=True)
    assert last["first"]["end"] == "15:00" and not last["later_strict"]


def _build(case, receipt, objects):
    req = audit.Request(case.symbol, case.day, case.day, receipt.frequency)
    fields = req.fields.split(",")
    o, high, low, close, volume, amount = case.market
    rows = []
    minutes = receipt.frequency == "5"
    for i, end in enumerate(audit._ends(case.day) if minutes else [None]):
        raw = dict(
            date=str(case.day), code=req.vendor_code, open=o, high=high, low=low, close=close,
            volume=volume, amount=amount, preclose=o, adjustflag=3, tradestatus=1, isST=0,
        )
        if minutes:
            v = volume//48
            total = amount//48
            raw.update(
                time=end.strftime("%Y%m%d%H%M%S000"), volume=v if i < 47 else volume-47*v,
                amount=total if i < 47 else amount-47*total+D(".01"),
                high=high-D(".03") if case.symbol == "600887.SH" else high,
            )
        rows.append([str(raw[k]) for k in fields])
    data = dict(
        request=req.parameters(), fields=fields, rows=rows, error_code="0", error_message="",
    )
    encoded = audit._encoded(data)
    pin = replace(receipt, sha256=sha256(encoded).hexdigest(), size=len(encoded))
    params = dict(
        **req.parameters(), observed_at_utc=pin.observed, response_sha256=pin.sha256,
        research_scope="raw_only", pit_verified=False,
    )
    b = SimpleNamespace(
        id=pin.batch_id, dataset=audit.DATASET, source_name=audit.SOURCE, source_type="api",
        file_path=None, status="success", error_message=None, row_count=len(rows),
        accepted_count=len(rows), rejected_count=0, request_params=params,
        started_at=datetime.fromisoformat(pin.observed),
        finished_at=datetime.fromisoformat(pin.finished),
    )
    v = SimpleNamespace(
        id=pin.snapshot_id, batch_id=b.id, dataset=audit.DATASET, source_name=audit.SOURCE,
        snapshot_date=case.day, row_hash=pin.sha256, raw_payload=data,
    )
    objects[ImportBatch, b.id] = b
    objects[RawVendorSnapshot, v.id] = v
    return pin


@pytest.fixture
def synthetic(monkeypatch):
    objects, seen = {}, []
    cases = tuple(replace(
        case, daily=_build(case, case.daily, objects), minutes=_build(case, case.minutes, objects),
    ) for case in audit.CASES)
    hashes = [r.sha256 for c in cases for r in (c.daily, c.minutes)]
    monkeypatch.setattr(audit, "CASES", cases)
    monkeypatch.setattr(audit, "EVIDENCE", sha256(audit._encoded(hashes)).hexdigest())

    def get(model, key):
        seen.append((model, key))
        return objects.get((model, key))

    @contextmanager
    def control():
        yield SimpleNamespace(get=get)

    monkeypatch.setattr(audit, "_control", control)
    return objects, seen


def test_read_only_four_references_report_disagreements_without_claiming_fills(synthetic):
    objects, seen = synthetic
    result = audit.run()
    assert len(seen) == 8 and set(seen) == set(objects)
    assert result["research_only"] and not result["execution_verified"]
    assert not result["pit_verified"] and not result["market_requeried"]
    a, b = result["cases"]
    assert not a["daily_minus_market"] and not b["daily_minus_market"]
    assert a["aggregate_minus_market"] == {"amount": D(".01")}
    assert b["aggregate_minus_market"] == {"amount": D(".01"), "high": D("-.03")}
    assert not a["complete_match"] and not b["complete_match"]


@pytest.mark.parametrize("bad", [
    "missing", "identity", "pair", "dataset", "frequency", "hash", "sample", "finished",
    "status", "latest", "clock", "counts", "scope",
])
def test_missing_changed_or_late_evidence_aborts(synthetic, bad):
    objects, _ = synthetic
    b = objects[ImportBatch, 24031]
    v = objects[RawVendorSnapshot, 21538]
    if bad == "missing":
        del objects[ImportBatch, b.id]
    elif bad == "identity":
        b.source_type = "file"
    elif bad == "pair":
        v.batch_id = 24033
    elif bad == "dataset":
        v.dataset = "other"
    elif bad == "frequency":
        b.request_params["frequency"] = "d"
    elif bad == "hash":
        v.row_hash = "0"*64
    elif bad == "sample":
        v.raw_payload["rows"][-1][3] = "1.02"
    elif bad == "finished":
        b.finished_at = None
    elif bad == "status":
        b.status = "failed"
    elif bad == "latest":
        b.finished_at = audit.CUTOFF.astimezone(UTC)
    elif bad == "clock":
        b.started_at -= timedelta(days=1)
    elif bad == "counts":
        b.accepted_count = 47
    else:
        b.request_params["pit_verified"] = True
    with pytest.raises(ValueError):
        audit.run()


@pytest.mark.parametrize("bad", ["missing", "duplicate", "lunch", "time", "price", "volume", "st"])
def test_verify_full_trading_sessions_even_after_receipt_check(synthetic, monkeypatch, bad):
    read = audit._read

    def change(db, case, receipt):
        rows = read(db, case, receipt)
        if receipt.frequency == "d":
            if bad == "st":
                rows[0]["isST"] = "1"
            return rows
        if bad == "missing":
            rows.pop()
        elif bad == "duplicate":
            rows[2]["time"] = rows[1]["time"]
        elif bad == "lunch":
            rows[24]["time"] = case.day.strftime("%Y%m%d120000000")
        elif bad == "time":
            rows[0]["time"] = case.day.strftime("%Y%m%d093000000")
        elif bad == "price":
            rows[0]["low"] = "NaN"
        elif bad == "volume":
            rows[0]["volume"] = "1.5"
        return rows

    monkeypatch.setattr(audit, "_read", change)
    with pytest.raises(ValueError):
        audit.run()
