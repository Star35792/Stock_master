"""No network or files. A direct profit report remains part of the same supplier."""

import json
from datetime import UTC, date, datetime
from decimal import Decimal as D

import pytest

from app.data_sources import eastmoney_direct_profit as api
from scripts.ingest import annual_direct_profit_market as compare
from tests.test_annual_gap_market import (  # noqa: F401
    AMOUNTS,
    BASE,
    NAMES,
    YEAR,
    _f10,
    sample as cohort,
)

job, gap = compare.archive, compare.gap
pytestmark = pytest.mark.usefixtures("cohort")


def _item(symbol=BASE, **changes):
    values = {key: AMOUNTS[k] for k, key in gap.F10.items()}
    row = _f10(symbol, "income", values)
    row.update(SECURITY_CODE=symbol[:6], SECURITY_TYPE_CODE="058001001", MINORITY_INTEREST=D(1))
    row.update(changes)
    return 3, date(2025, 1, 1), row


def _payload(symbol=BASE, **changes):
    row = _item(symbol, **changes)[-1]
    return json.dumps(dict(
        success=True, code=0, version="a", result=dict(count=1, pages=1, data=[row]),
    ), default=str)


def test_verified_page_is_read_once_and_does_not_collect_by_default(monkeypatch):
    raw = _payload()
    q = job.request(YEAR, "SH", 1)
    block = api.parse(raw, YEAR, "SH", 1)[2]
    assert block[0]["NETPROFIT"] == D(8)
    cap = job.store.Capture(q, datetime.now(UTC), raw, 1)
    monkeypatch.setattr(job, "SCOPE", ((YEAR, "SH"),))
    monkeypatch.setattr(job, "_stored", lambda: (NAMES, {q.key: (3, cap)}, {}, 0, 0))
    data, proof = job.load()
    assert proof["pages"] == 1 and proof["research_only"] and not proof["pit_verified"]
    assert data[BASE, YEAR][0] == 3
    monkeypatch.setattr(job, "_stored", lambda: (NAMES, {}, {}, 0, 0))
    with pytest.raises(ValueError, match="missing"):
        job.load()
    with pytest.raises(ValueError, match="bound"):
        job.load(persist=True)


@pytest.mark.parametrize("changes", [
    dict(CURRENCY="USD"), dict(ORG_CODE=""), dict(SECUCODE="000001.SZ"),
    dict(REPORT_TYPE="一季报"), dict(SECURITY_CODE="600000"),
    dict(UPDATE_DATE="2021-12-31"), dict(NETPROFIT=True), dict(MINORITY_INTEREST="NaN"),
])
def test_profit_page_rejects_wrong_identity_or_amount(changes):
    with pytest.raises(ValueError):
        api.parse(_payload(**changes), YEAR, "SH", 1)


def test_fail_closed_on_opaque_transport_error_or_incomplete_page(monkeypatch):
    def fail(*args):
        raise RuntimeError("sensitive query")

    monkeypatch.setattr(api, "fetch", fail)
    failure = job._capture(YEAR, "SH", 1)
    assert failure.error == "transport_error" and not failure.raw
    raw = _payload().replace('"count": 1', '"count": 2')
    monkeypatch.setattr(api, "fetch", lambda *args: raw)
    rejected = job._capture(YEAR, "SH", 1)
    assert rejected.error == "rejected_data" and rejected.raw == raw
    assert rejected.packet()["response_sha256"] == compare.sha256(raw.encode()).hexdigest()


def test_two_sources_and_richer_coverage_do_not_double_count_or_erase_prior(monkeypatch):
    base = gap.load()
    rows = {(s, YEAR): _item(s) for s in NAMES}
    monkeypatch.setattr(compare, "PRIOR", base.proof["comparison_sha256"])
    digest = gap.store.digest([(k, *rows[k]) for k in sorted(rows)])
    monkeypatch.setattr(compare, "RAW", digest)
    monkeypatch.setattr(compare, "COMPARED", 3)
    proof = dict(
        observations_sha256=digest, dataset=job.store.GINCOME, diagnostic_only=True,
        pit_verified=False, automatic_promotion=False, research_only=True, pages=80,
        rows=len(rows), keys_sha256=gap.store.digest(sorted(rows)), missing={"other": 1},
    )
    result = compare.compare(base, rows, proof)
    assert result["total"]["amounts_gain"] == 1
    assert result["total"]["amounts_confirmed"] == 3 and result["total"]["common"] == 3
    groups = result["cohorts"]
    assert groups["common"]["listed"] == 3
    for name, value in result["total"].items():
        assert value == groups["common"][name] + groups["outside_common"][name]
    proof["missing"]["other"] = 2
    assert result["source"]["missing"]["other"] == 1
    for change in (
        dict(diagnostic_only=1), dict(pit_verified=0), dict(research_only=None),
        dict(automatic_promotion=None), dict(pages=79), dict(rows=-1), dict(keys_sha256=""),
    ):
        with pytest.raises(ValueError, match="changed"):
            compare.compare(base, rows, {**proof, **change})
    assert not base.lookup(BASE, YEAR)["states"]["net_profit"]["confirmed"]
    rows[BASE, YEAR][2]["NETPROFIT"] = D(9)
    with pytest.raises(ValueError, match="changed"):
        compare.compare(base, rows, proof)


def test_same_source_conflicts_survive_rounding_and_suppress_consensus():
    row = gap.load().lookup(BASE, YEAR)
    row["derived"]["net_profit"] = D("7.99")
    result = compare.inspect(row, _item(NETPROFIT=D("8.01")))
    assert result["states"]["net_profit"]["cross"] == "same_source_conflict"
    assert result["conflicts"]["net_profit.derived.gincome"][2] == D("-0.02")
    assert not result["states"]["net_profit"]["confirmed"]
    row["hithink"]["basic_eps"] = D(0)
    assert compare.inspect(row, _item(BASIC_EPS=D(".00001")))["conflicts"]


def test_negative_minority_is_possible_but_absence_does_not_verify_attribution():
    row = gap.load().lookup(BASE, YEAR)
    case = compare.inspect(row, _item(PARENT_NETPROFIT=D(10), MINORITY_INTEREST=D(-2)))
    assert case["equations"] == {"tax": "verified", "attribution": "verified"}
    for minority, state in ((D(-1), "mismatch"), (None, "missing")):
        case = compare.inspect(row, _item(MINORITY_INTEREST=minority))
        assert case["equations"]["attribution"] == state
        assert case["states"]["net_profit"]["confirmed"] is (minority is None)


@pytest.mark.parametrize("kwargs", [
    dict(UPDATE_DATE="2026-04-20"), dict(ORG_CODE="501"), dict(TOTAL_PROFIT=D(11)),
])
def test_late_wrong_issuer_and_imbalanced_records_are_blocked(kwargs):
    row = gap.load().lookup(BASE, YEAR)
    assert not compare.inspect(row, _item(**kwargs))["states"]["net_profit"]["confirmed"]
    assert not compare.inspect(row, None)["states"]["net_profit"]["confirmed"]
