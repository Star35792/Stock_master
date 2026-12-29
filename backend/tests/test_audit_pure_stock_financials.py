"""Synthetic, in-memory tests of dated earnings evidence and sector applicability."""

import json
from contextlib import nullcontext
from datetime import date
from decimal import Decimal as D

import duckdb
import pytest

from app.repositories.fundamental.revision import statement_content_hash
from scripts.research import audit_pure_stock_financials as study

FIRST, LAST = study.DAYS
CODE = "600001.SH"
SEEN = "2026-10-29 15:59:59+00"


@pytest.fixture
def db():
    with duckdb.connect(":memory:", config=study.CONFIG) as con:
        con.execute("""
            CREATE SCHEMA market;
            CREATE SCHEMA fundamental;
            CREATE TABLE market.trading_calendar (
                trade_date DATE, exchange VARCHAR, is_open BOOLEAN
            );
            CREATE TABLE market.security_industry_history (
                symbol VARCHAR, industry VARCHAR, source_name VARCHAR, effective_from DATE,
                effective_to DATE, created_at TIMESTAMPTZ, updated_at TIMESTAMPTZ
            );
            CREATE TABLE fundamental.financial_statement_revision (
                symbol VARCHAR, statement_type VARCHAR, period VARCHAR, fiscal_period VARCHAR,
                fiscal_year INTEGER, period_end DATE, report_date DATE,
                created_at TIMESTAMPTZ, updated_at TIMESTAMPTZ, source_name VARCHAR,
                revision_no INTEGER, batch_id BIGINT, currency VARCHAR, metrics JSON,
                row_hash VARCHAR
            )
        """)
        con.executemany(
            "INSERT INTO market.trading_calendar VALUES (?, ?, true)",
            [(day, market) for day in study.DAYS for market in ("SH", "SZ")],
        )
        yield con


def _add(db, *, symbol=CODE, year=2025, kind="income", rev=1, announced=None,
         seen=SEEN, metrics=None, currency="CNY"):
    end = date(year, 12, 31)
    announced = announced or date(year + 1, 4, 30)
    if metrics is None:
        metrics = (
            dict(net_profit=100, parent_holder_net_profit=85, basic_eps=year-2022)
            if kind == "income" else dict(act_cash_flow_net=100)
        )
    digest = statement_content_hash(dict(
        metrics=metrics, currency=currency, report_date=announced, period_end=end,
    ))
    db.execute("""
        INSERT INTO fundamental.financial_statement_revision VALUES (
            ?, ?, 'annual', 'FY', ?, ?, ?, ?, ?, 'hithink_finance', ?, 128, ?, ?, ?
        )
    """, [
        symbol, kind, year, end, announced, seen, seen, rev, currency, json.dumps(metrics), digest,
    ])


def _firm(db, *, symbol=CODE, industry="电力"):
    for year in (2023, 2024, 2025):
        for kind in ("income", "cash_flow"):
            _add(db, symbol=symbol, year=year, kind=kind)
    db.execute("""
        INSERT INTO market.security_industry_history VALUES
        (?, ?, 'sw_industry_history', '2024-01-01', NULL, ?, ?)
    """, [symbol, industry, SEEN, SEEN])


def test_evidence_can_intersect_a_same_day_shortlist_and_cash_uses_consolidated_profit(db):
    _firm(db)
    _firm(db, symbol="688001.SH")
    _firm(db, symbol="000001.SZ")
    _add(db, symbol="000001.SZ", kind="cash_flow", rev=2, metrics={"act_cash_flow_net": 99})
    result = study._audit(db, FIRST)
    assert result["research_only"] and not result["automatic_promotion"]
    assert not result["pit_verified"] and not result["tradability_verified"]
    assert not result["survivorship_bias_resolved"]
    assert result["coverage"]["symbols_with_visible_reports"] == 3
    assert result["coverage"]["main_board_codes"] == 2
    assert result["coverage"]["quality"] == {"passed": 1, "cash_below_profit": 1}
    assert result["passed"].keys() == {CODE}
    evidence = result["passed"][CODE]
    assert evidence["total_operating_cash"] == evidence["total_net_profit"] == D("300")
    assert evidence["median_eps"] == D("2")
    assert evidence["industry"]["name"] == "电力"
    assert [r["income"]["period_end"].year for r in evidence["annual"]] == [2023, 2024, 2025]
    assert all(r["cash_flow"]["batch_id"] == 128 for r in evidence["annual"])


def test_first_available_at_midnight_shanghai_and_future_revision_do_not_leak(db):
    _firm(db)
    original = study._audit(db, FIRST)
    _add(
        db, rev=2, seen="2026-10-29 16:00:00+00",
        metrics=dict(parent_holder_net_profit=-1, net_profit=50, basic_eps=1),
    )
    _add(db, rev=3, announced=LAST, seen="2026-12-25 04:00:00+00")
    assert study._audit(db, FIRST) == original
    late = study._audit(db, LAST)
    assert late["coverage"]["versions"] == {1: 5, 2: 1}
    assert late["coverage"]["quality"] == {"nonpositive_earnings": 1}
    assert late["revisions_sha256"] != original["revisions_sha256"]
    assert not late["passed"]


def test_postdated_announcement_and_later_industry_update_block_earlier_evidence(db):
    _firm(db)
    db.execute("UPDATE market.security_industry_history SET updated_at='2026-11-11 09:00:00+00'")
    assert study._audit(db, FIRST)["coverage"]["industry"] == {"no_visible_industry": 1}
    assert CODE in study._audit(db, LAST)["passed"]
    _add(db, rev=2, announced=FIRST, metrics={})
    assert study._audit(db, FIRST)["coverage"]["versions"] == {1: 6}
    assert study._audit(db, LAST)["coverage"]["reports"] == {"unverified_revision": 1}


@pytest.mark.parametrize("label,reason", [
    ("保险Ⅱ", "financial"), ("多元金融", "financial"), ("银行Ⅱ", "financial"),
    ("证券Ⅱ", "financial"), ("申万-3202", "unmapped_industry"), ("综合Ⅱ", "unmapped_industry"),
    ("未核行业", "unmapped_industry"),
])
def test_excluded_industries_never_receive_the_cash_flow_filter(db, label, reason):
    _firm(db, industry=label)
    result = study._audit(db, FIRST)
    assert result["coverage"]["industry"] == {reason: 1}
    assert result["coverage"]["quality"] == {}
    assert not result["passed"]


def test_industry_intervals_are_half_open_no_fallback_and_no_overlap(db):
    _firm(db)
    db.execute("UPDATE market.security_industry_history SET effective_to=?", [FIRST])
    assert not study._audit(db, FIRST)["passed"]
    db.execute("UPDATE market.security_industry_history SET effective_to=NULL, source_name='old'")
    assert study._audit(db, FIRST)["coverage"]["industry"] == {"unverified_industry": 1}
    db.execute("INSERT INTO market.security_industry_history SELECT * FROM "
               "market.security_industry_history")
    assert study._audit(db, FIRST)["coverage"]["industry"] == {"overlapping_industries": 1}


def test_no_fallback_for_missing_annual_metrics_years_or_invalid_latest_revision(db):
    _firm(db)
    _add(db, kind="cash_flow", rev=2, metrics={})
    assert study._audit(db, FIRST)["coverage"]["reports"] == {"incomplete_metrics": 1}
    _add(db, rev=3, kind="cash_flow", currency="USD")
    assert study._audit(db, FIRST)["coverage"]["reports"] == {"unverified_revision": 1}
    db.execute("DELETE FROM fundamental.financial_statement_revision WHERE fiscal_year=2025")
    _add(db, year=2022)
    _add(db, year=2022, kind="cash_flow")
    assert study._audit(db, FIRST)["coverage"]["reports"] == {"incomplete_years": 1}


def test_content_integrity_and_unique_latest_version(db):
    _firm(db)
    db.execute("UPDATE fundamental.financial_statement_revision SET metrics='{}'")
    with pytest.raises(ValueError, match="revision hash"):
        study._audit(db, FIRST)
    _add(db, year=2023, kind="cash_flow")
    with pytest.raises(ValueError, match="ambiguous"):
        study._audit(db, FIRST)


def test_no_assumed_market_session(db):
    with pytest.raises(ValueError, match="session"):
        study._audit(db, date(2026, 12, 26))
    with pytest.raises(TypeError, match="date"):
        study._audit(db, "2026-12-25")


def test_no_visible_versions_make_no_claim_and_api_opens_only_capped_read_only_db(
    db, monkeypatch,
):
    _firm(db)
    db.execute("""
        UPDATE fundamental.financial_statement_revision
        SET created_at='2026-10-30 01:00:00+00', updated_at='2026-10-30 01:00:00+00'
    """)

    def connect(path, *, read_only, config):
        assert study.Path(path).as_posix() == "data/stock_master.duckdb"
        assert read_only is True
        assert config == {"threads": 1, "memory_limit": "192MB", "max_temp_directory_size": "0B"}
        return nullcontext(db)

    monkeypatch.setattr(study.Path, "is_file", lambda _: True)
    monkeypatch.setattr(study.duckdb, "connect", connect)
    earlier = study.audit(FIRST)
    assert earlier["coverage"]["main_board_codes"] == 0
    assert not earlier["passed"]
    assert CODE in study.audit(LAST)["passed"]


def test_cash_flow_sign_is_cumulative_and_boolean_payload_is_missing_evidence(db):
    _firm(db)
    _add(db, year=2023, kind="cash_flow", rev=2, metrics={"act_cash_flow_net": -1})
    _add(db, year=2024, kind="cash_flow", rev=2, metrics={"act_cash_flow_net": 201})
    assert study._audit(db, FIRST)["passed"][CODE]["total_operating_cash"] == D("300")
    _add(db, year=2025, kind="cash_flow", rev=2, metrics={"act_cash_flow_net": True})
    assert study._audit(db, FIRST)["coverage"]["reports"] == {"incomplete_metrics": 1}
