"""Offline provenance, accounting and announcement checks for annual observations."""

import json
from contextlib import nullcontext
from datetime import UTC, date, datetime
from decimal import Decimal as D

import duckdb
import pytest

from app.repositories.fundamental.revision import statement_content_hash
from scripts.ingest import annual_financial_market as m

SYMBOL = "600001.SH"
LIFE = (date(2008, 1, 1), None)
LATE = datetime(2026, 12, 29, tzinfo=UTC)
METRICS = {
    "income": dict(
        net_profit=100, parent_holder_net_profit=82, basic_eps=1,
        profit_total=120, income_tax_expense=20,
    ),
    "balance": dict(assets_total=1000, total_debt=400, holder_equity_total=600),
    "cash_flow": dict(
        act_cash_flow_net=250, invest_cash_flow_net=-60,
        financing_cash_flow_net=-20, cash_equivalents_net_addition=170,
    ),
}


@pytest.fixture
def db():
    with duckdb.connect(":memory:", config={
        "threads": 1, "memory_limit": "96MB", "max_temp_directory_size": "0B",
    }) as db:
        db.execute("""
            CREATE SCHEMA market;
            CREATE SCHEMA fundamental;
            CREATE TABLE market.security(
                symbol VARCHAR, security_type VARCHAR, list_date DATE, delist_date DATE
            );
            CREATE TABLE fundamental.financial_statement_revision (
                symbol VARCHAR, fiscal_year INTEGER, statement_type VARCHAR, revision_no INTEGER,
                period_end DATE, report_date DATE, source_name VARCHAR, batch_id BIGINT,
                currency VARCHAR, created_at TIMESTAMPTZ, updated_at TIMESTAMPTZ,
                row_hash VARCHAR, metrics JSON, period VARCHAR, fiscal_period VARCHAR
            )
        """)
        db.execute("INSERT INTO market.security VALUES (?, 'stock', ?, ?)", [SYMBOL, *LIFE])
        yield db


def _put(done, request, observed, data, count):
    raw = json.dumps(data)
    capture = m.archive.store.Capture(request, observed, raw, count)
    done[request.key] = (len(done)+1, capture)


def _summary(done, year, *, at=LATE, **changes):
    day = f"{year+1}-03-31"
    row = dict(
        SECUCODE=SYMBOL, SECURITY_CODE=SYMBOL[:6], SECURITY_TYPE_CODE="058001001",
        ORG_CODE="00012", REPORTDATE=f"{year}-12-31", NOTICE_DATE=day, EITIME=day,
        UPDATE_DATE=day, BASIC_EPS="1.0", DEDUCT_BASIC_EPS=None,
        TOTAL_OPERATE_INCOME=9999, PARENT_NETPROFIT=82, WEIGHTAVG_ROE=None, BPS=None, MGJYXJJE=2,
    )
    data = dict(success=True, code=0, result=dict(pages=1, count=1, data=[{**row, **changes}]))
    _put(done, m.archive.summary(year, 1), at, data, 1)


def _early(at=LATE, *, changes=None):
    done = {}
    for kind in m.hi.PATHS:
        rows = []
        for year in (2021, 2020, 2019, 2018, 2017):
            extra = (changes or {}).get((year, kind), {})
            rows.append(dict(
                thscode=SYMBOL, ticker=SYMBOL[:6], period="annual", fiscal_period="FY",
                currency="CNY", fiscal_year=year,
                period_end_ms=m.hi._date_to_ms(date(year, 12, 31)),
                report_date_ms=m.hi._date_to_ms(date(year+1, 3, 30)),
                **{**METRICS[kind], **extra},
            ))
        group = dict(thscode=SYMBOL, timestamp=rows[0]["period_end_ms"], item=rows)
        _put(done, m.archive.statement(kind, (SYMBOL,)), at,
             dict(code=0, data=dict(item=[group])), len(rows))
    for year in range(2017, 2022):
        _summary(done, year, at=at)
    return done


def _recent(db, year, kind, *, rev=1, at=LATE, **changes):
    metrics = {**METRICS[kind], **changes}
    end, reported = date(year, 12, 31), date(year+1, 3, 31)
    digest = statement_content_hash(dict(
        period_end=end, report_date=reported, currency="CNY", metrics=metrics,
    ))
    db.execute("""
        INSERT INTO fundamental.financial_statement_revision
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'CNY', ?, ?, ?, ?, 'annual', 'FY')
    """, [
        SYMBOL, year, kind, rev, end, reported, m.HI, 999+year, at, at, digest, json.dumps(metrics),
    ])


def _market(db, done):
    return m._build((SYMBOL,), done.copy(), db)


def test_api_is_read_only_ex_post_cannot_satisfy_real_receipt_clock(db, monkeypatch):
    done = _early()
    monkeypatch.setattr(m.archive, "load", lambda: ((SYMBOL,), done.copy()))
    monkeypatch.setattr(m.archive.store, "path", lambda: "memory-test")

    def connect(path, *, read_only, config):
        assert path == "memory-test" and read_only is True
        assert config == {"threads": 1, "memory_limit": "192MB", "max_temp_directory_size": "0B"}
        return nullcontext(db)

    monkeypatch.setattr(m.duckdb, "connect", connect)
    market = m.load_market()
    day = date(2022, 4, 1)
    assert market.observe(SYMBOL, day) is None
    assert market.reason(SYMBOL, day) == "not_observed"
    rows = market.historical(SYMBOL, day)
    assert [r.year for r in rows] == [2019, 2020, 2021]
    assert all(r.observed_at == LATE and len(r.refs) == 4 for r in rows)
    assert rows[-1].source_day == date(2022, 3, 31)
    assert rows[-1].basic_eps == D(1) and isinstance(rows[-1].net_profit, D)
    proof = market.proof
    assert proof["ex_post"] and proof["research_only"] and not proof["pit_verified"]
    assert not proof["automatic_promotion"] and proof["matched"] == 5
    assert proof["by_year"]["2016"] == {"missing_summary": 1}
    assert proof["historical_statement_rows"] == 15 and proof["first_revision_rows"] == 0
    assert proof["missing_by_kind_while_listed"]["2016"] == {
        "summary": 1, "cash_flow": 1, "balance": 1, "income": 1,
    }
    assert proof["matched_diagnostics"]["different_announcement_days"] == 5
    assert proof["snapshots"]["2022-06-30"]["historical_only"] == {"ok": 1}
    assert proof["snapshots"]["2022-06-30"]["observed"] == {"not_observed": 1}
    proof["matched"] = 7
    assert market.proof["matched"] == 5
    with pytest.raises(AttributeError):
        rows[0].basic_eps = D("2")
    with pytest.raises(TypeError):
        market._years[SYMBOL, 2021] = None


def test_visible_only_after_shanghai_local_receipt_and_latest_provider_date(db):
    done = _early(at=datetime(2022, 4, 1, 16, 1, tzinfo=UTC))
    market = _market(db, done)
    assert market.observe(SYMBOL, date(2022, 4, 2)) is None
    assert market.observe(SYMBOL, date(2022, 4, 3))[-1].year == 2021
    for field in ("NOTICE_DATE", "UPDATE_DATE", "EITIME"):
        changed = done.copy()
        _summary(changed, 2021, **{field: "2022-07-01 01:02:03"})
        proxy = _market(db, changed)
        assert proxy.historical(SYMBOL, date(2022, 7, 1)) is None
        assert proxy.historical(SYMBOL, date(2022, 7, 2))[-1].year == 2021


def test_no_stale_version_fallback_after_disclosure_or_annual_cutoff(db):
    done = _early()
    market = _market(db, done)
    assert market.historical(SYMBOL, date(2022, 3, 30))[-1].year == 2020
    assert market.historical(SYMBOL, date(2022, 3, 31)) is None
    assert market.historical(SYMBOL, date(2023, 4, 30))[-1].year == 2021
    assert market.historical(SYMBOL, date(2023, 5, 1)) is None
    _summary(done, 2022)
    market = _market(db, done)
    assert market.reason(SYMBOL, date(2023, 4, 1), historical=True) == "missing_statement"
    assert market.historical(SYMBOL, date(2023, 4, 1)) is None


def test_newer_store_keeps_first_exact_version_through_source_boundary(db):
    at = datetime(2023, 4, 1, tzinfo=UTC)
    done = _early(at)
    _summary(done, 2022, at=at)
    for kind in m.hi.PATHS:
        _recent(db, 2022, kind, at=at)
    day = date(2023, 4, 5)
    row = _market(db, done).observe(SYMBOL, day)[-1]
    assert [r.revision for r in row.refs] == [1, 1, 1, None]
    assert row.total_debt == D(400)
    _recent(db, 2022, "income", rev=2, at=datetime(2023, 8, 1, tzinfo=UTC), net_profit=-80)
    changed = _market(db, done)
    assert changed.observe(SYMBOL, day)[-1] == row
    assert changed.observe(SYMBOL, date(2023, 8, 1))[-1] == row
    assert changed.reason(SYMBOL, date(2023, 8, 2)) == "revised"
    db.execute("UPDATE fundamental.financial_statement_revision SET row_hash='bad'")
    with pytest.raises(ValueError, match="hash"):
        _market(db, done)


def test_three_recent_years_still_need_their_individual_summary_receipts(db):
    done = {}
    for year in range(2022, 2026):
        at = datetime(year+1, 4, 1, tzinfo=UTC)
        for kind in m.hi.PATHS:
            _recent(db, year, kind, at=at)
        _summary(done, year, at=at if year < 2025 else LATE)
    market = _market(db, done)
    assert market.proof["first_revision_rows"] == 12
    assert [r.year for r in market.observe(SYMBOL, date(2026, 3, 30))] == [2022, 2023, 2024]
    assert market.observe(SYMBOL, date(2026, 4, 2)) is None
    assert market.observe(SYMBOL, m.END) is None
    assert [r.year for r in market.historical(SYMBOL, m.END)] == [2023, 2024, 2025]


@pytest.mark.parametrize("key,value,reason", [
    ("BASIC_EPS", "1.00011", "eps_mismatch"),
    ("BASIC_EPS", None, "missing_or_invalid_metrics"),
    ("PARENT_NETPROFIT", "82.011", "parent_mismatch"),
    ("ORG_CODE", "00345", "issuer_changed"),
])
def test_missing_or_mismatched_annual_observation_cannot_reach_consumer(db, key, value, reason):
    done = _early()
    _summary(done, 2021, **{key: value})
    market = _market(db, done)
    day = date(2022, 6, 30)
    assert market.reason(SYMBOL, day, historical=True) == reason
    assert market.historical(SYMBOL, day) is None
    assert market.observe(SYMBOL, day) is None


def test_tolerances_are_absolute_and_nonzero_foreign_exchange_gap_is_disclosed(db):
    done = _early(changes={(2021, "cash_flow"): {"cash_equivalents_net_addition": 200}})
    _summary(done, 2021, BASIC_EPS="1.0001", PARENT_NETPROFIT="82.01")
    market = _market(db, done)
    row = market.historical(SYMBOL, date(2022, 5, 1))[-1]
    assert row.parent_delta == D("-0.01") and row.eps_delta == D("-0.0001")
    assert row.cash_unexplained == D("30")
    assert market.proof["matched_diagnostics"]["cash_unexplained_over_cent"] == 1
    assert not market.proof["cash_fx_reconciled"]
    assert not m._match(D(".00001"), D(0), m.EPS_UNIT)
    assert not m._match(D(".00001"), D("-.00001"), m.EPS_UNIT)


@pytest.mark.parametrize("kind,key,value,reason", [
    ("income", "income_tax_expense", None, "missing_profit_or_tax"),
    ("income", "profit_total", 80, "income_unbalanced"),
    ("income", "net_profit", None, "missing_or_invalid_metrics"),
    ("cash_flow", "act_cash_flow_net", None, "missing_cash_flow"),
    ("balance", "assets_total", 998, "unbalanced"),
    ("balance", "total_debt", -400, "unbalanced"),
])
def test_income_balance_and_cash_evidence_are_required(db, kind, key, value, reason):
    market = _market(db, _early(changes={(2021, kind): {key: value}}))
    assert market.proof["by_year"]["2021"] == {reason: 1}
    assert market.historical(SYMBOL, date(2022, 6, 30)) is None


def test_observations_require_a_listed_three_year_window_and_valid_catalog(db):
    db.execute("UPDATE market.security SET list_date='2019-01-01',delist_date='2022-10-01'")
    market = _market(db, _early())
    assert market.historical(SYMBOL, date(2022, 3, 1)) is None
    assert market.historical(SYMBOL, date(2022, 7, 1))
    assert market.historical(SYMBOL, date(2022, 10, 1)) is None
    assert market.reason("600002.SH", m.END) == "outside_universe"
    with pytest.raises(ValueError, match="period"):
        market.historical(SYMBOL, date(2026, 12, 26))
    db.execute("UPDATE market.security SET symbol='600003.SH'")
    with pytest.raises(ValueError, match="universe"):
        _market(db, _early())


def test_batch_identity_and_missing_provenance(db):
    done = _early()
    key = m.archive.statement("balance", (SYMBOL,)).key
    _, cap = done[key]
    done[key] = (1, cap)
    with pytest.raises(ValueError, match="identity"):
        _market(db, done)
    del done[key]
    assert _market(db, done).proof["by_year"]["2021"] == {"missing_statement": 1}
    done["phantom"] = (1, cap)
    with pytest.raises(ValueError, match="unrecognized"):
        _market(db, done)


def test_lost_or_ambiguous_version_never_replaced_by_older_vendor_data(db):
    done = _early()
    _summary(done, 2022)
    for kind in m.hi.PATHS:
        _recent(db, 2022, kind)
    day = date(2023, 6, 30)
    market = _market(db, done)
    assert market.historical(SYMBOL, day)[-1].year == 2022
    assert market.proof["first_revision_rows"] == 3
    db.execute("UPDATE fundamental.financial_statement_revision SET batch_id=NULL "
               "WHERE statement_type='balance'")
    assert _market(db, done).historical(SYMBOL, day) is None
    _recent(db, 2022, "income")
    with pytest.raises(ValueError, match="revision chain"):
        _market(db, done)


def test_capture_must_not_predate_content_or_the_disclosure_it_carries(db):
    done = _early()
    _summary(done, 2021, at=datetime(2022, 3, 1, tzinfo=UTC))
    market = _market(db, done)
    assert market.proof["by_year"]["2021"] == {"inconsistent_dates": 1}
    assert market.historical(SYMBOL, date(2022, 6, 30)) is None


def test_disagreement_is_bound_to_evidence_digest_without_changing_accepted_evidence(db):
    done = _early()
    _summary(done, 2020, PARENT_NETPROFIT="-1")
    first = _market(db, done)
    other = _early()
    _summary(other, 2020, PARENT_NETPROFIT="-2")
    second = _market(db, other)
    assert first.proof["receipts_sha256"] != second.proof["receipts_sha256"]
    assert first.proof["reconciliation_sha256"] != second.proof["reconciliation_sha256"]
    assert first.proof["observations_sha256"] == second.proof["observations_sha256"]
    assert first.proof["discrepancy_examples"]["parent_mismatch"]["deltas"][0] == "83"
    assert first.historical(SYMBOL, date(2022, 6, 30)) is None
