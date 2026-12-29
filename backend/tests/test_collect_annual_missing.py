"""In-memory records exercise planning, routing, error retention and exact resumption."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from scripts.ingest import collect_annual_missing as collect
from tests.test_eastmoney_missing import SYMBOL, envelope, record

store, f10 = collect.store, collect.f10
EXTRA = "002717.SZ"


def test_year_end_scope_is_historical_and_limits_additional_issuer(monkeypatch):
    monkeypatch.setattr(collect.annual, "YEARS", range(2022, 2026))
    monkeypatch.setattr(collect, "EXPECTED_NAMES", 3)
    monkeypatch.setattr(collect, "EXPECTED_GAPS", 1)
    lives = {
        SYMBOL: (date(2022, 12, 31), date(2024, 12, 31)),
        EXTRA: (date(2022, 1, 1), None),
        "600001.SH": (date(2020, 1, 1), date(2022, 12, 31)),
    }
    summary = dict.fromkeys([*collect.EXTRA, (SYMBOL, 2023)], SimpleNamespace(org="100"))
    plan = collect._scope(lives, summary)
    assert set(plan.targets) == {(SYMBOL, 2022), *collect.EXTRA}
    assert plan.issuers == dict.fromkeys(collect.EXTRA, "100")
    del summary[SYMBOL, 2023]
    with pytest.raises(ValueError, match="coverage"):
        collect._scope(lives, summary)


def test_years_grouped_in_fives_without_inventing_intervening_dates():
    years = (2025, 2023, 2022, 2019, 2018, 2016)
    targets = {(SYMBOL, y): 4 for y in years}
    a, b = collect._jobs(targets, ("income",))
    assert a.years == years[:5] and b.years == years[5:]
    assert a.request().dataset == store.MISSING and a.request().source == "eastmoney"
    assert a.request().params["code"] == "SZ000961"
    assert a.request().key != b.request().key


@pytest.fixture
def harness(monkeypatch):
    plan = collect.Scope(
        (SYMBOL, EXTRA), ((SYMBOL, 2021), (SYMBOL, 2022), (SYMBOL, 2023), (EXTRA, 2022)),
        {(EXTRA, 2022): "10005817"},
    )
    h = SimpleNamespace(plan=plan, calls=[], captures={}, missing=set(), groups=[], fail=None)

    def read(dataset):
        assert dataset == store.MISSING
        return plan.names, h.captures.copy()

    def append(group, names):
        assert names == plan.names and 1 <= len(group) <= store.MAX_GROUP
        h.groups.append(len(group))
        saved = []
        for cap in group:
            assert cap.request.dataset == store.MISSING
            cap.packet()
            batch = len(h.captures)+1
            h.captures[batch] = cap
            saved.append(batch)
        return saved

    def fetch(kind, symbol, years, *, company_type):
        h.calls.append((kind, symbol, years, company_type))
        if h.fail is not None:
            return h.fail()
        rows = []
        for year in years:
            if (kind, symbol, year) in h.missing:
                continue
            org = {(SYMBOL, 2021): "证券", (SYMBOL, 2022): "银行"}.get((symbol, year), "通用")
            if kind != "income":
                assert company_type == f10.COMPANY_TYPES[org]
            rows.append(record(kind, symbol, year, org))
        return envelope(*rows) if rows else json.dumps(f10._EMPTY)

    monkeypatch.setattr(collect, "scope", lambda: plan)
    monkeypatch.setattr(store, "read", read)
    monkeypatch.setattr(store, "append", append)
    monkeypatch.setattr(f10, "fetch", fetch)
    monkeypatch.setattr(collect, "sleep", lambda _: None)
    return h


def test_offline_first_partial_resume_routing_and_no_duplicate_download(harness):
    h = harness
    first = collect.run()
    assert first["pending_income"] == 2 and not h.calls and not h.captures
    partial = collect.run(collect=True, limit=1)
    assert partial["new_requests"] == 1 and partial["pending_income"] == 1
    assert not partial["all_requests_archived"] and partial["three_statements"] == 0
    assert h.calls == [("income", SYMBOL, (2023, 2022, 2021), 4)]
    assert collect.run()["receipts_sha256"] == partial["receipts_sha256"]
    complete = collect.run(collect=True)
    assert complete["three_statements"] == 4 and complete["received"] == 12
    assert complete["batches"] == 10 and complete["new_requests"] == 9
    assert complete["all_requests_archived"] and not complete["pit_verified"]
    assert h.calls[1] == ("income", EXTRA, (2022,), 4)
    assert ("balance", SYMBOL, (2021,), 1) in h.calls
    assert ("cash_flow", SYMBOL, (2022,), 3) in h.calls
    assert collect.run(collect=True) == dict(complete, new_requests=0)
    rows, proof = collect.load()
    assert proof["observations_sha256"] == complete["observations_sha256"]
    ref, row = rows[SYMBOL, 2022, "cash_flow"]
    assert ref.kind == "cash_flow" and ref.source == "eastmoney"
    assert ref.sha256 == h.captures[ref.batch_id].packet()["response_sha256"]
    assert row["ORG_TYPE"] == "银行" and len(h.calls) == 10


def test_reported_empty_results_are_not_retried_untyped_only_after_routed(harness):
    h = harness
    h.missing = {("income", SYMBOL, 2023), ("cash_flow", SYMBOL, 2023)}
    report = collect.run(collect=True)
    assert report["all_requests_archived"] and report["income_missing"] == 1
    assert report["unreported"] == {"income": 1, "cash_flow": 1, "balance": 0}
    assert report["unresolved"] == 1 and report["three_statements"] == 3
    assert h.calls[-2:] == [(k, SYMBOL, (2023,), 4) for k in ("cash_flow", "balance")]
    assert collect.run(collect=True)["new_requests"] == 0
    assert len(h.calls) == len(h.captures)


@pytest.mark.parametrize("failure", ["rate", "wrong_date", "bad_body"])
def test_single_request_failure_is_preserved_stops_and_has_no_secret(harness, failure):
    h = harness

    def fail():
        if failure == "wrong_date":
            return envelope(record(year=2017))
        if failure == "bad_body":
            return "private token"
        raise HTTPError("https://example.org/private", 429, "secret", None, None)

    h.fail = fail
    reason = {"rate": "f10_http_429", "wrong_date": "rejected_data", "bad_body": "invalid_response"}
    with pytest.raises(RuntimeError, match=reason[failure]):
        collect.run(collect=True)
    assert len(h.calls) == len(h.captures) == 1
    cap = h.captures[1]
    assert bool(cap.raw) == (failure == "wrong_date")
    assert cap.error == reason[failure] and "private" not in str(cap.packet())
    offline = collect.run()
    assert offline["errors"] == {reason[failure]: 1}
    assert len(h.calls) == 1 and offline["pending_income"] == 2


def test_bounds_include_prior_receipts_and_reserve_room_before_network(harness, monkeypatch):
    h = harness
    collect.run(collect=True, limit=1)
    with monkeypatch.context() as p:
        p.setattr(collect, "MAX_REQUESTS", 1)
        assert collect.run(collect=True)["new_requests"] == 0
    monkeypatch.setattr(collect, "MAX_BYTES", f10.MAX_BYTES)
    assert collect.run(collect=True)["new_requests"] == 0
    assert len(h.captures) == len(h.calls) == 1


def test_review_rejects_duplicate_out_of_scope_or_changed_issuer(harness):
    h = harness
    collect.run(collect=True, limit=1)
    first = h.captures[1]
    with pytest.raises(ValueError, match="multiple successful"):
        collect.review(h.plan, {1: first, 2: first})
    job = collect.Job("income", SYMBOL, (2019,), 4)
    foreign = store.Capture(job.request(), datetime.now(UTC), envelope(record(year=2019)), 1)
    with pytest.raises(ValueError, match="unplanned"):
        collect.review(h.plan, {1: foreign})
    drift = h.plan._replace(issuers={(SYMBOL, 2023): "9"})
    with pytest.raises(ValueError, match="issuer"):
        collect.review(drift, {1: first})
    with pytest.raises(ValueError, match="count"):
        collect.review(h.plan, {1: replace(first, count=0)})


@pytest.mark.parametrize(("collect_flag", "limit"), [
    (False, 1), (True, 0), (True, 1501), (True, True), ("yes", 1),
])
def test_bad_cli_budget_cannot_start_io(collect_flag, limit, monkeypatch):
    monkeypatch.setattr(collect, "scope", lambda: pytest.fail("no reads"))
    with pytest.raises(ValueError):
        collect.run(collect=collect_flag, limit=limit)
