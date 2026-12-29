"""The closed residual audit has no network, database or file dependency in tests."""

import json
from contextlib import nullcontext
from datetime import UTC, date, datetime
from decimal import Decimal
from urllib.error import HTTPError

import pytest

from app.data_sources import eastmoney_profit_attribution as api
from scripts.ingest import collect_profit_attribution as job

KEY = ("600188.SH", 2025)


def _payload(symbol=KEY[0], year=KEY[1], **changes):
    item = dict.fromkeys((*api.direct.COLUMNS, *api.EXTRA))
    item.update(
        SECUCODE=symbol, SECURITY_CODE=symbol[:6], SECURITY_TYPE_CODE="058001001",
        ORG_CODE="1234", ORG_TYPE="通用", CURRENCY="CNY", REPORT_TYPE="年报",
        REPORT_DATE=f"{year}-12-31 00:00:00", NOTICE_DATE=f"{year + 1}-03-30 00:00:00",
        UPDATE_DATE=f"{year + 1}-04-03 00:00:00", TOTAL_PROFIT=100, INCOME_TAX=10,
        NETPROFIT=90, PARENT_NETPROFIT=89, MINORITY_INTEREST="-0.05", NETPROFIT_OTHER="1.05",
        NETPROFIT_BALANCE=0,
    )
    item.update(changes)
    return json.dumps(dict(
        success=True, code=0, version="1", result=dict(count=1, pages=1, data=[item]),
    ))


def _receipt(key=KEY, **changes):
    return job.store.Capture(
        job.request(*key), datetime(2026, 7, 1, tzinfo=UTC), _payload(*key, **changes), 1,
    )


def _reference(key=KEY):
    row, _ = api.parse(_payload(*key), *key)
    original = {name: row[name] for name in api.direct.COLUMNS}
    return 15, date(2026, 6, 30), original, job._residuals(original)


def test_targeted_single_year_request_exact_scope_and_precision():
    assert len(set(api.SCOPE)) == len(api.SCOPE) == 20
    assert len({job.request(*k).key for k in api.SCOPE}) == 20
    params = api.request_params(*KEY)
    assert params["pageSize"] == params["pageNumber"] == 1
    assert params["reportName"] == "RPT_F10_FINANCE_GINCOME"
    assert params["columns"].split(",") == [*api.direct.COLUMNS, *api.EXTRA]
    assert "EFFECT_TP_BALANCE" not in api.EXTRA and "TOTAL_PROFIT_BALANCE" in api.EXTRA
    assert [k for k in api.SCOPE if api.request_params(*k)["columns"] == "ALL"] == [api.DISCOVERY]
    assert '(SECUCODE="600188.SH")' in params["filter"]
    assert "(REPORT_DATE='2025-12-31')" in params["filter"]
    assert job.request(*KEY).dataset == job.store.ATTRIBUTION
    for invalid in (("600188.SZ", 2025), ("000063.SZ", 2021), ("600188.SH", 2025.0)):
        with pytest.raises(ValueError, match="outside"):
            api.request_params(*invalid)
    row, version = api.parse(_payload().replace('"1.05"', "1.05"), *KEY)
    assert version == "1"
    assert row["NETPROFIT_OTHER"] == Decimal("1.05")
    assert row["NETPROFIT_BALANCE"] == Decimal(0)
    assert row["TOTAL_PROFIT_BALANCE"] is None and "EFFECT_TP_BALANCE" not in row
    assert job._residuals(row) == dict(tax=0, attribution=Decimal("1.05"))
    assert job._residuals({**row, "MINORITY_INTEREST": None})["attribution"] is None


def test_rejects_false_success_malformed_or_duplicate_source_rows():
    data = json.loads(_payload())
    del data["result"]["data"][0]["EFFECT_TP_OTHER"]
    for invalid in (
        json.dumps(data), _payload("600015.SH"), _payload(CURRENCY="USD"),
        _payload(REPORT_TYPE="中报"), _payload(UPDATE_DATE="2019-01-01 00:00:00"),
        _payload(NETPROFIT_OTHER=True), _payload(EFFECT_TP_OTHER="NaN"),
        _payload().replace('"count": 1', '"count": 2'),
        _payload().replace('"pages": 1', '"pages": 1, "pages": 1'),
        _payload().replace('"success": true', '"success": false'),
        " " * (api.MAX_BYTES + 1),
    ):
        with pytest.raises(ValueError):
            api.parse(invalid, *KEY)


def test_rejects_redirects_and_does_not_repeat_or_log_http_refusal(monkeypatch):
    seen, stored = [], []

    def denied(*key):
        seen.append(key)
        raise HTTPError("sensitive", 403, "forbidden", {}, None)

    assert api._NoRedirect().redirect_request() is None
    monkeypatch.setattr(api, "fetch", denied)
    monkeypatch.setattr(job, "sleep", lambda _: None)
    monkeypatch.setattr(job.archive, "_save", lambda group, _: stored.extend(group))
    with pytest.raises(RuntimeError, match="http_403"):
        job._collect((), api.SCOPE, 20, 500_000)
    assert seen == [api.SCOPE[0]]
    assert len(stored) == 1 and stored[0].error == "http_403" and not stored[0].raw
    assert "sensitive" not in str(stored[0].packet())
    with pytest.raises(ValueError, match="capacity"):
        job._collect((), api.SCOPE, 20, 499_999)
    assert len(seen) == 1


def test_observed_version_changes_block_attribution_but_preserve_raw_fields():
    ref = _reference()
    case = job._inspect(KEY, ref, (17, _receipt()))
    assert case["equal"] == {"attribution": ["NETPROFIT_OTHER"]}
    for field, altered in (
        ("UPDATE_DATE", "2026-04-04 00:00:00"), ("ORG_CODE", "5678"),
        ("PARENT_NETPROFIT", 90), ("BASIC_EPS", 0),
    ):
        case = job._inspect(KEY, ref, (18, _receipt(**{field: altered})))
        assert case["changed"] == [field] and case["equal"] == case["opposite"] == {}
        assert case["fields"]["NETPROFIT_OTHER"] == Decimal("1.05")


def test_offline_readback_resume_and_idempotence(monkeypatch):
    keys, receipts, names, calls = api.SCOPE[:2], {}, ("600188.SH",), []
    monkeypatch.setattr(api, "SCOPE", keys)
    monkeypatch.setattr(job.archive, "UNIVERSE", job.store.digest(names))
    monkeypatch.setattr(job.im, "_guard", nullcontext)
    monkeypatch.setattr(job.store, "read", lambda _: (names, receipts.copy()))
    monkeypatch.setattr(job, "sleep", lambda _: None)

    def save(group, universe):
        assert universe == names
        for record in group:
            receipts[1 + len(receipts)] = record

    def fetch(*k):
        calls.append(k)
        return _payload(*k)

    monkeypatch.setattr(job.archive, "_save", save)
    monkeypatch.setattr(api, "fetch", fetch)
    refs = {k: _reference(k) for k in keys}
    with pytest.raises(ValueError, match="missing"):
        job._audit(refs, persist=False)
    assert not calls
    receipts[1] = _receipt(keys[0])
    result = job._audit(refs, persist=True)
    assert result == job._audit(refs, persist=False) == job._audit(refs, persist=True)
    assert result["comparable"] == 2 and result["independent_source"] is False
    assert calls == [keys[1]]
    receipts[3] = receipts[1]
    with pytest.raises(ValueError, match="duplicate"):
        job._audit(refs, persist=False)


def test_baseline_requires_both_exact_hash_and_matching_annual_scope(monkeypatch):
    rows = {KEY: _reference()[:3]}
    digest = job.store.digest([(KEY, *rows[KEY])])
    monkeypatch.setattr(job, "BASELINE", digest)
    monkeypatch.setattr(api, "SCOPE", (KEY,))
    proof = dict(
        observations_sha256=digest, dataset=job.store.GINCOME, pages=80, rows=1,
        pit_verified=False, automatic_promotion=False, diagnostic_only=True,
        research_only=True, keys_sha256=job.store.digest(sorted(rows)),
    )
    assert job._baseline(rows, proof)[KEY] == _reference()
    for changes in (
        dict(pages=79), dict(pit_verified=True), dict(automatic_promotion=True),
        dict(observations_sha256="changed"), dict(dataset=job.store.ATTRIBUTION),
        dict(research_only=False), dict(keys_sha256=None),
    ):
        with pytest.raises(ValueError, match="different frozen"):
            job._baseline(rows, {**proof, **changes})
    rows[KEY][2]["INCOME_TAX"] = None
    with pytest.raises(ValueError, match="different frozen"):
        job._baseline(rows, proof)


def test_denied_projection_and_actual_success_coexist_without_retrying(monkeypatch):
    key = api.DISCOVERY
    names = ("600188.SH",)
    rejected = json.dumps({
        "code": 9501, "success": False, "result": None,
        "message": "EFFECT_TP_BALANCE返回字段不存在",
    })
    denial = job.store.Capture(
        job._declined_query(), datetime(2026, 7, 1, tzinfo=UTC), rejected, 0, "rejected_data",
    )
    records = {11: denial, 13: _receipt(key)}
    monkeypatch.setattr(api, "SCOPE", (key,))
    monkeypatch.setattr(job.archive, "UNIVERSE", job.store.digest(names))
    monkeypatch.setattr(job.im, "_guard", nullcontext)
    monkeypatch.setattr(job.store, "read", lambda _: (names, records))
    monkeypatch.setattr(api, "fetch", lambda *_: pytest.fail("no second fetch"))
    result = job._audit({key: _reference(key)}, persist=True)
    assert result["errors"] == {11: "rejected_data"}
    assert result["raw_receipts"] == 2
    assert result["raw_bytes"] == result["bytes"] + len(rejected.encode())
    assert result["non_null"]["NETPROFIT_BALANCE"] == 1
    assert result["nonzero"]["NETPROFIT_BALANCE"] == 0
    assert result["unavailable"] == ["EFFECT_TP_BALANCE"]
    assert result["diagnosis"]["other_equals_attribution"] == [key]
    assert not result["diagnosis"]["unresolved"]


def test_other_cannot_resolve_the_tax_difference_or_replace_missing_amount():
    ref = _reference()
    case = job._inspect(KEY, ref, (17, _receipt()))
    # Another table and same-sized signed difference do not validate this equation.
    altered = {**case, "residuals": {**case["residuals"], "tax": Decimal("-1.05")}}
    status = job._diagnosis([altered])
    assert status["unresolved"] == [KEY] and status["other_equals_attribution"] == [KEY]
    receipt = _receipt(NETPROFIT_OTHER=None, TOTAL_PROFIT_BALANCE="1.05")
    missing = job._inspect(KEY, ref, (18, receipt))
    status = job._diagnosis([missing])
    assert status["unresolved"] == [KEY] and not status["other_equals_attribution"]
    changed = job._inspect(KEY, ref, (19, _receipt(ORG_CODE="9999")))
    assert job._diagnosis([changed]) == {
        "unresolved": [], "other_equals_attribution": [], "changed_versions": [KEY],
    }
