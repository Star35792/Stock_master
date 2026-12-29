"""Synthetic financial statements, real parsers, and a disposable in-memory revision store."""

import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal as D, localcontext

import pytest

from scripts.ingest import annual_crosscheck_market as audit
from tests import test_annual_financial_market as fixture

annual_db = fixture.db
SYMBOL, YEAR = audit.EXAMPLE
VALUES = {
    "INCOME": dict(
        TOTAL_PROFIT="120", INCOME_TAX="20", PARENT_NETPROFIT="82",
        OPERATE_PROFIT=109, TOTAL_OPERATE_INCOME=230,
    ),
    "CASHFLOW": dict(
        NETCASH_OPERATE=250, NETCASH_INVEST=-60, NETCASH_FINANCE=-20,
        CCE_ADD=170, BEGIN_CCE=100, END_CCE=270,
    ),
    "BALANCE": dict(TOTAL_ASSETS=1000, TOTAL_LIABILITIES=400, TOTAL_EQUITY=600),
}


def _row(plan, code=None, **changes):
    report, year, venue = plan
    code = code or (SYMBOL[:6] if venue == "SH" else "000001")
    return {
        "SECUCODE": code+"."+venue, "SECURITY_CODE": code, "SECURITY_TYPE_CODE": "058001001",
        "ORG_CODE": "00012", "REPORT_DATE": f"{year}-12-31", "NOTICE_DATE": f"{year+1}-03-31",
        "DATE_TYPE_CODE": "001", "REPORT_TYPE_CODE": "001", "DATA_STATE": "2",
        **dict.fromkeys(audit.em.NUMERIC[report]), **VALUES[report], **changes,
    }


def _put(prior, plan, rows, page=1, total=1):
    request = audit.checks.statement(plan, page)
    raw = json.dumps(dict(success=True, code=0, result=dict(
        pages=(total+499)//500, count=total, data=rows,
    )))
    capture = audit.store.Capture(request, fixture.LATE, raw, len(rows))
    batch = prior[request.key][0] if request.key in prior else 5000+len(prior)
    prior[request.key] = batch, capture


def _prior():
    prior = {}
    for plan in audit.checks.SCOPE:
        _put(prior, plan, [_row(plan)])
    return prior


@pytest.fixture
def inputs(annual_db, monkeypatch):
    monkeypatch.setattr(fixture, "SYMBOL", SYMBOL)
    annual_db.execute("UPDATE market.security SET symbol=?", [SYMBOL])
    original = fixture._early()
    fixture._summary(original, YEAR)
    for kind in audit.annual.METRICS:
        fixture._recent(annual_db, YEAR, kind)
    prior = _prior()

    def offline(dataset=audit.store.DATASET):
        assert dataset in (audit.store.DATASET, audit.store.CHECKS)
        return (SYMBOL,), (original if dataset == audit.store.DATASET else prior).copy()

    def connect(path, *, read_only, config):
        assert path == "isolated-memory" and read_only
        assert config == {"threads": 1, "memory_limit": "192MB", "max_temp_directory_size": "0B"}
        return nullcontext(annual_db)

    monkeypatch.setattr(audit.archive, "load", offline)
    monkeypatch.setattr(audit.store, "path", lambda: "isolated-memory")
    monkeypatch.setattr(audit.duckdb, "connect", connect)
    monkeypatch.setattr(audit.em, "fetch", lambda *_: pytest.fail("external fetch"))
    return original, prior


def test_all_plans_accounting_and_receipt_trace_are_diagnostic_only(inputs):
    data = audit.load_crosscheck()
    proof = data.proof
    assert proof["pages"]["plans"] == proof["pages"]["pages"] == 60
    assert proof["pages"]["listed_rows"] == 30
    assert proof["pages"]["rows"] == dict.fromkeys(audit.em.REPORTS, 20)
    assert proof["total"]["listed"] == 10
    assert proof["total"]["no_blocking_issue"] == 6
    assert proof["total"]["core"] == {"matched": 6, "eastmoney_only_complete": 4}
    assert proof["by_year"]["2023"]["fields"]["net_profit"] == {"exact": 1}
    assert proof["ex_post"] and proof["diagnostic_only"] and proof["research_only"]
    assert not proof["pit_verified"] and not proof["automatic_promotion"]
    assert not hasattr(data, "observe")
    row = data.lookup(SYMBOL, YEAR)
    assert not row["issues"] and row["hithink"] == row["eastmoney"]
    assert row["eastmoney"][audit.PARENT] == D(82) != row["eastmoney"]["net_profit"]
    assert row["eastmoney_derived"] == {"net_profit": "TOTAL_PROFIT - INCOME_TAX"}
    assert row["eastmoney_other"]["OPERATE_PROFIT"] == D(109)
    assert row["eastmoney"]["basic_eps"] == row["summary"]["basic_eps"] == D(1)
    assert all(v == 0 for v in row["residuals"].values())
    assert row["refs"]["hithink"]["income"]["revision"] == 1
    assert data.lookup(SYMBOL, 2019)["refs"]["hithink"]["income"]["revision"] is None
    for source, kinds in row["refs"].items():
        assert len(kinds) == (3 if source == "hithink" else 4)
        for info in kinds.values():
            assert info["batch_id"] > 0 and len(info["sha256"]) == 64
            assert info["days"][0] == date(2024, 3, 31)
            assert info["observed_at"] == fixture.LATE
    assert proof["revision_example"]["hithink"]["net_profit"] == "100"
    row["hithink"]["net_profit"] = D(10)
    proof.clear()
    data.issues().clear()
    assert data.lookup(SYMBOL, YEAR)["hithink"]["net_profit"] == 100
    assert data.proof and data.issues()


def test_single_source_missing_and_listing_boundaries(inputs, annual_db):
    _, prior = inputs
    plan = ("BALANCE", YEAR, "SH")
    _put(prior, plan, [_row(plan, "600881")])
    annual_db.execute("UPDATE market.security SET list_date='2022-01-01',delist_date='2024-12-31'")
    data = audit.load_crosscheck()
    assert data.proof["total"]["listed"] == 2
    assert data.lookup(SYMBOL, 2021) is None and data.lookup(SYMBOL, 2024) is None
    assert data.lookup("000001.SZ", 2023) is None
    assert data.lookup(SYMBOL, YEAR)["tables"]["balance"] == "hithink_only"
    assert data.lookup(SYMBOL, 2022)["tables"]["balance"] == "eastmoney_only"
    assert data.issues()["missing_eastmoney.balance"] == ((SYMBOL, YEAR),)
    assert data.issues()["missing_hithink.income"] == ((SYMBOL, 2022),)
    assert data.issues()["missing_eastmoney.summary"] == ((SYMBOL, 2022),)


@pytest.mark.parametrize("report,changes,field,state", [
    ("INCOME", dict(INCOME_TAX=None, NETPROFIT=100), "net_profit", "hithink_only"),
    ("INCOME", dict(TOTAL_PROFIT=None, NETPROFIT=100), "net_profit", "hithink_only"),
    ("INCOME", dict(PARENT_NETPROFIT="82.01"), audit.PARENT, "rounded"),
    ("INCOME", dict(PARENT_NETPROFIT="82.011"), audit.PARENT, "mismatch"),
    ("INCOME", dict(TOTAL_PROFIT="-21000"), "net_profit", "mismatch"),
    ("BALANCE", dict(TOTAL_ASSETS="1000.05"), "assets_total", "mismatch"),
    ("CASHFLOW", dict(NETCASH_OPERATE=None), "act_cash_flow_net", "hithink_only"),
    ("CASHFLOW", dict(NETCASH_OPERATE="250.001"), "act_cash_flow_net", "rounded"),
    ("CASHFLOW", dict(NETCASH_FINANCE="0"), "financing_cash_flow_net", "mismatch"),
])
def test_decimal_differences_and_no_implicit_net_profit(inputs, report, changes, field, state):
    _, prior = inputs
    plan = (report, YEAR, "SH")
    _put(prior, plan, [_row(plan, **changes)])
    with localcontext(prec=4):
        data = audit.load_crosscheck()
        row = data.lookup(SYMBOL, YEAR)
    assert row["states"][field] == state
    assert data.proof["by_year"][str(YEAR)]["fields"][field] == {state: 1}
    if state == "hithink_only":
        assert row["eastmoney"][field] is None and row["deltas"][field] is None
    else:
        assert row["deltas"][field] == row["hithink"][field] - row["eastmoney"][field]
    if state == "mismatch":
        assert (SYMBOL, YEAR) in data.issues()["mismatch."+field]
        assert data.proof["largest_mismatches"][field]["delta"] == str(row["deltas"][field])
    if changes.get("TOTAL_PROFIT") == "-21000":
        assert data.proof["mismatch_bands"]["net_profit"] == {"over_10000": 1}


@pytest.mark.parametrize("field,value,reason", [
    ("BEGIN_CCE", None, "not_checkable.cash_change_residual"),
    ("END_CCE", 900, "unbalanced.cash_change_residual"),
    ("ORG_CODE", "999", "issuer_conflict"),
    ("NOTICE_DATE", "2027-04-03", "inconsistent_dates.eastmoney.cash_flow"),
])
def test_amount_equality_does_not_clear_inconsistent_identity_dates_or_cash(
    inputs, field, value, reason,
):
    _, prior = inputs
    plan = ("CASHFLOW", YEAR, "SH")
    _put(prior, plan, [_row(plan, **{field: value})])
    data = audit.load_crosscheck()
    row = data.lookup(SYMBOL, YEAR)
    assert row["amounts"] == "matched" and reason in row["issues"]
    assert data.proof["by_year"][str(YEAR)]["no_blocking_issue"] == 0


def test_summary_does_not_vote_twice_and_correction_does_not_replace_first(inputs, annual_db):
    original, _ = inputs
    fixture._summary(original, YEAR, PARENT_NETPROFIT=83)
    fixture._recent(
        annual_db, YEAR, "income", rev=2, at=datetime(2026, 12, 30, tzinfo=UTC), net_profit=20,
    )
    data = audit.load_crosscheck()
    row = data.lookup(SYMBOL, YEAR)
    assert row["eastmoney"][audit.PARENT] == row["hithink"][audit.PARENT] == 82
    assert row["summary"][audit.PARENT] == 83
    assert row["eastmoney_parent_delta"] == -1 and row["parent_summary_delta"] == -1
    assert "eastmoney_parent_inconsistent" in row["issues"]
    assert "superseded.income" in row["issues"]
    assert row["hithink"]["net_profit"] == 100
    assert row["refs"]["hithink"]["income"]["superseded"] == date(2026, 12, 30)


def test_501st_receipt_is_linked_before_filtering_the_universe():
    prior = _prior()
    plan = ("BALANCE", YEAR, "SH")
    _put(prior, plan, [_row(plan, str(n)) for n in range(600001, 600501)], total=501)
    _put(prior, plan, [_row(plan, "600501")], page=2, total=501)
    expected = prior[audit.checks.statement(plan, 2).key][0]
    details, info = audit._details(prior, {"600501.SH": fixture.LIFE}, set())
    assert info["pages"] == 61 and info["listed_rows"] == 1
    assert details["600501.SH", YEAR, "balance"].ref.batch_id == expected


def test_coverage_requires_every_scope_even_when_receipts_agree_with_truncated_plan(
    inputs, monkeypatch,
):
    _, prior = inputs
    plan = audit.checks.SCOPE[-1]
    monkeypatch.setattr(audit.checks, "SCOPE", audit.checks.SCOPE[:-1])
    del prior[audit.checks.statement(plan, 1).key]
    with pytest.raises(ValueError, match="scope"):
        audit.load_crosscheck()


def test_unexplained_cash_is_separate_from_a_cash_change_identity(inputs):
    original, prior = inputs
    original.update(fixture._early(changes={
        (2021, "cash_flow"): {"cash_equivalents_net_addition": 160},
    }))
    plan = ("CASHFLOW", 2021, "SH")
    _put(prior, plan, [_row(plan, CCE_ADD=160, END_CCE=260)])
    data = audit.load_crosscheck()
    row = data.lookup(SYMBOL, 2021)
    assert row["residuals"]["cash_change_residual"] == 0
    assert row["residuals"]["fx_residual"] == row["residuals"]["hithink_cash_unexplained"] == -10
    assert not row["issues"] and "fx_residual" in row["warnings"]
    assert data.proof["cash_fx_reconciled"] is False


def test_missing_on_both_sides_is_not_a_zero_match_or_an_imputed_summary(inputs):
    _, prior = inputs
    plan = ("INCOME", 2016, "SH")
    _put(prior, plan, [_row(plan, "600117")])
    data = audit.load_crosscheck()
    row = data.lookup(SYMBOL, 2016)
    assert row["tables"]["income"] == "missing"
    assert row["states"]["net_profit"] == "missing"
    assert row["deltas"]["net_profit"] is None and row["states"][audit.EPS] == "missing"
    assert audit._compare(D("0.001"), D(0)) == ("mismatch", D("0.001"))


def test_a_different_receipt_for_the_same_numbers_must_change_the_digest(inputs):
    _, prior = inputs
    first = audit.load_crosscheck().proof
    key = audit.checks.statement(("BALANCE", YEAR, "SH"), 1).key
    batch, cap = prior[key]
    prior[key] = batch, replace(cap, raw=cap.raw+" ")
    second = audit.load_crosscheck().proof
    assert first["total"] == second["total"]
    assert first["pages"]["receipts_sha256"] != second["pages"]["receipts_sha256"]
    assert first["comparison_sha256"] != second["comparison_sha256"]
    assert first["issues_sha256"] == second["issues_sha256"]


@pytest.mark.parametrize("error", ["unscoped", "duplicate", "incomplete", "missing", "wrong"])
def test_untrusted_evidence_fails_closed_before_analysis(inputs, error):
    original, prior = inputs
    key = next(iter(prior))
    batch, cap = prior[key]
    if error == "unscoped":
        prior["phantom"] = 9000, cap
    elif error == "duplicate":
        prior[key] = next(iter(original.values()))[0], cap
    elif error == "incomplete":
        prior[key] = batch, replace(cap, count=2)
    elif error == "missing":
        del prior[key]
    else:
        prior[key] = batch, replace(cap, request=replace(cap.request, dataset=audit.store.DATASET))
    with pytest.raises(ValueError):
        audit.load_crosscheck()


def _part(year=2022, kind="balance", *, batch=8002, assets="1000"):
    amounts = {**fixture.METRICS[kind], "assets_total": assets}
    return audit.annual._Part(
        audit.annual.Reference(
            audit.annual.HI, kind, batch, audit.store.digest(batch), fixture.LATE,
        ),
        (date(year+1, 3, 31),), tuple(D(amounts[k]) for k in audit.annual.METRICS[kind]),
    )


@pytest.mark.parametrize("assets,changed", [("1000.0", False), ("1000.001", True)])
def test_supplement_identifies_every_late_replacement_and_preserves_the_first_run(
    inputs, annual_db, assets, changed,
):
    annual_db.execute("""
        UPDATE fundamental.financial_statement_revision
        SET created_at='2024-03-30 10:00:00+00', updated_at='2024-03-30 10:00:00+00'
        WHERE statement_type='balance'
    """)
    baseline = audit.load_crosscheck()
    late = "inconsistent_dates.hithink.balance"
    assert late in baseline.lookup(SYMBOL, YEAR)["issues"]
    supplied = {
        (SYMBOL, 2022, "balance"): _part(),
        (SYMBOL, YEAR, "balance"): _part(YEAR, assets=assets),
    }
    second = audit.load_crosscheck(supplement=supplied)
    assert second.proof == audit.load_crosscheck(supplement=dict(reversed(supplied.items()))).proof
    supplied.clear()
    info = second.proof["supplement"]
    assert info["base_comparison_sha256"] == baseline.proof["comparison_sha256"]
    assert info["base_issues_sha256"] == baseline.proof["issues_sha256"]
    assert second.proof["comparison_sha256"] != baseline.proof["comparison_sha256"]
    assert info["rows"] == 2 and info["batches"] == 1
    assert info["filled_missing"] == 1 and info["replaced_late_same"] == int(not changed)
    assert info["replaced_late_changed"] == int(changed)
    assert info["by_year"]["2022"] == {"filled_missing": 1}
    assert info["changed_keys"] == ([[SYMBOL, YEAR, "balance"]] if changed else [])
    filled = second.lookup(SYMBOL, 2022)
    assert filled["supplement"]["balance"]["before"] is None
    assert filled["tables"]["balance"] == "both"
    row = second.lookup(SYMBOL, YEAR)
    assert late not in row["issues"]
    change = row["supplement"]["balance"]
    assert change["changed_fields"] == (("assets_total",) if changed else ())
    assert change["before"]["ref"]["revision"] == 1
    assert change["before"]["values"]["assets_total"] == D(1000)
    assert change["after"]["ref"]["batch_id"] == 8002
    assert change["after"]["values"]["assets_total"] == D(assets)
    assert row["states"]["assets_total"] == ("rounded" if changed else "exact")
    assert "supplement" not in second.lookup(SYMBOL, 2018)
    assert audit.load_crosscheck(supplement=None).proof == baseline.proof
    assert "supplement" not in baseline.proof


def test_may_not_overwrite_a_report_received_on_its_shanghai_announcement_day(inputs, annual_db):
    annual_db.execute("""
        UPDATE fundamental.financial_statement_revision
        SET created_at='2024-03-30 16:01:00+00', updated_at='2024-03-30 16:01:00+00'
        WHERE statement_type='balance'
    """)
    with pytest.raises(ValueError, match="timely"):
        audit.load_crosscheck(supplement={(SYMBOL, YEAR, "balance"): _part(YEAR)})


@pytest.mark.parametrize("case", [
    "wrong_source", "wrong_kind", "missing_batch", "reused_batch", "invalid_sha",
    "bad_timestamp", "not_disclosed", "wrong_fiscal_year", "bad_values", "superseded",
    "wrong_symbol", "bad_length", "conflicting_batch", "bad_key", "empty_evidence",
])
def test_supplement_rejects_unverified_replacements_and_bad_lineage(inputs, case):
    part = _part()
    ref = part.ref
    key = (SYMBOL, 2022, "balance")
    changes = {
        "wrong_source": dict(ref=ref._replace(source="eastmoney")),
        "wrong_kind": dict(ref=ref._replace(kind="income")),
        "missing_batch": dict(ref=ref._replace(batch_id=0)),
        "reused_batch": dict(ref=ref._replace(batch_id=5000)),
        "invalid_sha": dict(ref=ref._replace(sha256="bad")),
        "bad_timestamp": dict(ref=ref._replace(observed_at=datetime(2024, 1, 1))),
        "not_disclosed": dict(days=(date(2027, 3, 31),)),
        "wrong_fiscal_year": dict(days=(date(2022, 12, 31),)),
        "bad_values": dict(values=(True, D(400), D(600))),
        "superseded": dict(superseded=date(2025, 7, 1)),
        "bad_length": dict(values=()),
    }
    if case == "wrong_symbol":
        key = ("600551.SH", 2022, "balance")
    elif case == "bad_key":
        key = (SYMBOL, 2022)
    supplied = {key: part._replace(**changes.get(case, {}))}
    if case == "conflicting_batch":
        supplied[SYMBOL, 2022, "income"] = _part(kind="income")
    if case == "empty_evidence":
        supplied[key] = None
    with pytest.raises(ValueError, match="supplement"):
        audit.load_crosscheck(supplement=supplied)
