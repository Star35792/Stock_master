"""Synthetic accepted-fact rows. These tests never read the user's live data."""

import json
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, Inexact, localcontext

import duckdb
import pytest

from app.repositories.fundamental.revision import statement_content_hash
from scripts.research import financial_quality as q, financial_quality_audit as audit

AS_OF = date(2026, 12, 25)
CUTOFF = datetime(2026, 12, 24, 16, tzinfo=UTC)
SEEN = CUTOFF - timedelta(days=3)
SYMBOL = "600001.SH"


def _record(year, kind, values, *, peer=False):
    row = audit.Revision(
        SYMBOL, year, kind, "annual", "FY", 1, date(year, 12, 31), date(year + 1, 4, 29),
        SEEN, SEEN, q.SECONDARY if peer else q.PRIMARY, 22 if peer else 11, "CNY", "", "",
    )
    return _payload(row, **values)


def _payload(row, **changes):
    values = {**json.loads(row.metrics or "{}"), **changes}
    digest = statement_content_hash({**row._asdict(), "metrics": values})
    return row._replace(metrics=json.dumps(values), row_hash=digest)


def _history(*, peer=False, profits=(10, -10, 25)):
    rows = []
    for y, net in zip(range(2023, 2026), profits, strict=True):
        last = y == 2025
        balance = {
            "assets_total": 1000 if last else 500, "total_current_assets": 250 if last else 200,
            "total_debt": 700 if last else 300, "holder_equity_total": 300 if last else 200,
            q.LONG: 160 if last else 130, "non_current_nets_total": 750 if last else 300,
        }
        income = {
            "profit_total": net + 1, "net_profit": net, "income_tax_expense": 1,
            "operating_income": 500 if last else 250,
        }
        for kind, values in (
            ("balance", balance), ("income", income), ("cash_flow", {q.CASH: 25}),
        ):
            rows.append(_record(y, kind, values, peer=peer))
    return rows


@pytest.fixture
def db():
    with duckdb.connect(":memory:", config=audit.CONFIG) as db:
        db.execute("""
          CREATE SCHEMA market;
          CREATE SCHEMA fundamental;
          CREATE TABLE market.security(
              symbol VARCHAR, exchange VARCHAR, security_type VARCHAR, currency VARCHAR,
              list_date DATE, delist_date DATE, source_name VARCHAR,
              created_at TIMESTAMPTZ, updated_at TIMESTAMPTZ
          );
          CREATE TABLE market.security_industry_history(
              symbol VARCHAR, industry VARCHAR, source_name VARCHAR, effective_from DATE,
              effective_to DATE, created_at TIMESTAMPTZ, updated_at TIMESTAMPTZ
          );
          CREATE TABLE fundamental.financial_statement_revision(
              symbol VARCHAR, fiscal_year INTEGER, statement_type VARCHAR, period VARCHAR,
              fiscal_period VARCHAR, revision_no INTEGER, period_end DATE, report_date DATE,
              created_at TIMESTAMPTZ, updated_at TIMESTAMPTZ, source_name VARCHAR,
              batch_id BIGINT, currency VARCHAR, row_hash VARCHAR, metrics JSON
          );
        """)
        db.execute("""
            INSERT INTO market.security
            VALUES (?, 'SH', 'stock', 'CNY', '2000-01-01', NULL, ?, ?, ?)
        """, [SYMBOL, q.PRIMARY, SEEN, SEEN])
        db.execute("""
            INSERT INTO market.security_industry_history
            VALUES (?, '软件开发', 'sw_industry_history', '2010-01-01', NULL, ?, ?)
        """, [SYMBOL, SEEN, SEEN])
        yield db


def _insert(db, rows):
    db.executemany("""
        INSERT INTO fundamental.financial_statement_revision
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, rows)


def _observe(db, peer=()):
    report = audit.audit(db, as_of=AS_OF, symbols=[SYMBOL])
    assert report["research_only"] and report["fiscal_years"] == [2023, 2024, 2025]
    assert report["diagnostic_only"] and not report["pit_verified"]
    row = report["results"][0]
    assert row["five_point_score"] is None
    if not peer or row["status"] == "excluded":
        return row
    # Exercise the private numerical comparison using synthetic sources only.
    rows = audit._statements(db, [SYMBOL], AS_OF, CUTOFF)
    return audit._audit_symbol(SYMBOL, 2023, {
        q.PRIMARY: audit._group(rows, [SYMBOL], AS_OF, CUTOFF),
        q.SECONDARY: audit._group(peer, [SYMBOL], AS_OF, CUTOFF),
    })


def test_primary_only_uses_percentage_points_and_does_not_publish_score(db):
    _insert(db, _history())
    row = _observe(db)
    assert row["status"] == "unconfirmed" and row["five_point_score"] is None
    assert {g["source"] for g in row["gaps"]} == {q.SECONDARY}
    assert all(g["reason"] == "independent_projection_unavailable" for g in row["gaps"])
    assert len(row["evidence"]) == 9
    data = row["primary_diagnostics"]
    assert data["previous"]["roe"] == "-0.05000000"
    assert data["latest"]["roe"] == "0.10000000"
    assert data["roe_change_pp"] == "15.00000000"
    assert data["cash_coverage"]["status"] == "nonpositive_profit"


def test_revenue_uses_annual_net_profit_roe_and_two_distinct_growth_definitions(db):
    _insert(db, _history())
    with localcontext(prec=4) as ctx:
        ctx.traps[Inexact] = True
        data = _observe(db)["primary_diagnostics"]
        assert ctx.traps[Inexact]
    history = data["annual_revenue"]
    assert history["comparisons"] == [
        dict(prior_year=2023, year=2024, roe=data["previous"]["roe"], growth="0.00000000",
             growth_blockers=[]),
        dict(prior_year=2024, year=2025, roe=data["latest"]["roe"], growth="1.00000000",
             growth_blockers=[]),
    ]
    # 250, 250, 500: fitted slope 125, arithmetic mean 1000/3, CAGR sqrt(2)-1.
    assert history["normalized_ols_slope_per_year"] == "0.37500000"
    assert history["cagr"] == "0.41421356" and not history["trend_blockers"]


@pytest.mark.parametrize("sales,changes,slope,cagr", [
    ((100, 120, 144), ("0.20000000", "0.20000000"), "0.18131868", "0.20000000"),
    ((100, 200, 144), ("1.00000000", "-0.28000000"), "0.14864865", "0.20000000"),
    ((144, 120, 100), ("-0.16666667", "-0.16666667"), "-0.18131868", "-0.16666667"),
    ((100, 100, 100), ("0.00000000", "0.00000000"), "0.00000000", "0.00000000"),
    ((100, 0, 144), ("-1.00000000", None), "0.27049180", "0.20000000"),
    ((100, 100, 0), ("0.00000000", "-1.00000000"), "-0.75000000", "-1.00000000"),
])
def test_revenue_does_not_require_unrelated_statements_or_positive_profit(
    db, sales, changes, slope, cagr,
):
    _insert(db, [_record(y, "income", {q.SALES: v}) for y, v in enumerate(sales, 2023)])
    row = _observe(db)
    assert row["status"] == "unconfirmed"
    data = row["primary_diagnostics"]["annual_revenue"]
    assert tuple(r["growth"] for r in data["comparisons"]) == changes
    assert all(r["roe"] is None for r in data["comparisons"])
    assert data["normalized_ols_slope_per_year"] == slope and data["cagr"] == cagr
    if not sales[1]:
        assert data["comparisons"][1]["growth_blockers"] == [
            dict(year=2024, reason="nonpositive_base_revenue")
        ]


@pytest.mark.parametrize("direction,rounded", [(1, "0.00000001"), (-1, "-0.00000001")])
def test_adjacent_growth_and_cagr_round_exact_half_steps_only_at_display(db, direction, rounded):
    # Each step changes by exactly +/-5e-9. Float conversion would lose the last fen.
    base = 200_000_000
    amounts = (base**2, base * (base + direction), (base + direction)**2)
    _insert(db, [
        _record(y, "income", {q.SALES: f"{fen // 100}.{fen % 100:02}"})
        for y, fen in enumerate(amounts, 2023)
    ])
    revenue = _observe(db)["primary_diagnostics"]["annual_revenue"]
    assert [pair["growth"] for pair in revenue["comparisons"]] == [rounded, rounded]
    assert revenue["cagr"] == rounded


@pytest.mark.parametrize("value,reason", [
    (None, "missing_operating_income"), ("0.001", "fractional_fen"),
    (-250, "negative_sales"), (0, "nonpositive_base_revenue"),
])
def test_opening_revenue_is_diagnostic_only_and_never_substituted(db, value, reason):
    rows = _history()
    rows[0] = _payload(rows[0], operating_income=250)
    rows[1] = _payload(rows[1], operating_income=value, total_revenue=250)
    _insert(db, rows)
    row = _observe(db)
    history = row["primary_diagnostics"]["annual_revenue"]
    early, late = history["comparisons"]
    assert early["growth"] is None and early["roe"] == "-0.05000000"
    assert early["growth_blockers"] == history["trend_blockers"]
    assert history["trend_blockers"][0]["year"] == 2023
    assert late["growth"] == "1.00000000" and late["roe"] == "0.10000000"
    assert history["normalized_ols_slope_per_year"] is history["cagr"] is None
    if value == 0:
        assert history["trend_blockers"][0]["reason"] == reason
    else:
        gap, = (g for g in row["gaps"] if g["source"] == q.PRIMARY)
        assert gap["fields"] == {q.SALES: reason}
    assert q.SALES not in q.requirements(opening=True)["income"]
    peer = _history(peer=True)
    peer[1] = _payload(peer[1], operating_income=None)
    assert _observe(db, peer)["five_point_score"]["points"] == 5


@pytest.mark.parametrize("middle", ["missing", "negative", "duplicate", "bad_hash", "unknown"])
def test_bad_middle_statement_never_bridges_opening_and_final_revenue(db, middle):
    a, b, c = _history()[1::3]
    invalid = {
        "missing": [], "negative": [_payload(b, operating_income=-1)],
        "duplicate": [b, b], "unknown": [b._replace(fiscal_year=None)],
        "bad_hash": [b._replace(row_hash="bad")],
    }[middle]
    _insert(db, [a, *invalid, c])
    row = _observe(db)
    assert row["status"] == "blocked"
    sales = row["primary_diagnostics"]["annual_revenue"]
    assert sales["normalized_ols_slope_per_year"] is sales["cagr"] is None
    assert all(r["growth"] is None for r in sales["comparisons"])
    assert sales["trend_blockers"] == [
        dict(year=2024, reason="missing_or_invalid_operating_income")
    ]
    assert all(r["growth_blockers"] == sales["trend_blockers"] for r in sales["comparisons"])


def test_opening_revenue_uses_visible_revision_and_conflicting_evidence_is_not_published(db):
    rows = _history()
    _insert(db, rows)
    original = _observe(db)
    newer = _payload(rows[1], operating_income=500)._replace(
        revision_no=2, created_at=CUTOFF, updated_at=CUTOFF,
    )
    _insert(db, [newer])
    assert _observe(db) == original
    when = CUTOFF - timedelta(seconds=1)
    db.execute("""
        UPDATE fundamental.financial_statement_revision SET created_at=?, updated_at=?
        WHERE revision_no=2
    """, [when, when])
    revised = _observe(db)
    history = revised["primary_diagnostics"]["annual_revenue"]
    assert history["comparisons"][0]["growth"] == "-0.50000000"
    assert history["normalized_ols_slope_per_year"] == history["cagr"] == "0.00000000"
    assert revised["evidence"][1]["row_hash"] == newer.row_hash
    conflict = _observe(db, _history(peer=True))
    assert conflict["status"] == "conflict" and conflict["primary_diagnostics"] is None
    assert conflict["conflicts"] == [dict(year=2023, field=q.SALES, reason="amount_mismatch")]
    db.execute("""
        UPDATE fundamental.financial_statement_revision SET row_hash='' WHERE revision_no=2
    """)
    history = _observe(db)["primary_diagnostics"]["annual_revenue"]
    assert history["comparisons"][0]["growth"] is history["cagr"] is None
    assert history["comparisons"][1]["growth"] == "1.00000000"


def test_independent_sides_and_same_revision_liability_split(db):
    rows = _history()
    rows[6] = _payload(rows[6], total_non_current_liabilities=None, total_current_liabilities=540)
    _insert(db, rows)
    row = _observe(db, _history(peer=True))
    assert row["status"] == "score_matched" and row["five_point_score"]["points"] == 5
    assert row["gaps"] == []
    assert any(e["derived"].get(q.LONG) == "total_debt-" + q.SHORT for e in row["evidence"])
    assert row["primary_diagnostics"]["latest"]["leverage"] == "0.21333333"
    # Total liabilities rose relative to assets. The existing long-term flag is independent.
    latest = row["primary_diagnostics"]["year_end_debt_to_assets"][-1]
    assert latest["change_from_prior_year_pp"] == "10.00000000"
    assert row["five_point_score"]["flags"]["decreasing_leverage"]


def test_year_end_balance_does_not_need_an_income_statement_or_liability_maturity_split(db):
    balances = [_payload(r, total_non_current_liabilities=None) for r in _history()[::3]]
    balances[1] = _payload(balances[1], total_debt=0, holder_equity_total=500)
    _insert(db, balances)
    row = _observe(db)
    assert row["status"] == "unconfirmed" and row["five_point_score"] is None
    detail = row["primary_diagnostics"]
    assert not detail["previous"] and not detail["latest"] and detail["cash_coverage"] is None
    assert detail["year_end_debt_to_assets"] == [
        dict(year=2023, ratio="0.60000000", change_from_prior_year_pp=None),
        dict(year=2024, ratio="0.00000000", change_from_prior_year_pp="-60.00000000"),
        dict(year=2025, ratio="0.70000000", change_from_prior_year_pp="70.00000000"),
    ]
    assert {g["year"] for g in row["gaps"] if g["reason"] == "unusable_fields"} == {2024, 2025}


def test_ratio_change_is_in_percentage_points_before_display_rounding(db):
    _insert(db, [
        _record(year, "balance", dict(assets_total=3, total_current_assets=1, total_debt=debt,
                                      holder_equity_total=3-debt))
        for year, debt in ((2024, 1), (2025, 2))
    ])
    with localcontext(prec=4) as ctx:
        ctx.traps[Inexact] = True
        ratios = _observe(db)["primary_diagnostics"]["year_end_debt_to_assets"]
    assert ratios == [
        dict(year=2024, ratio="0.33333333", change_from_prior_year_pp=None),
        dict(year=2025, ratio="0.66666667", change_from_prior_year_pp="33.33333333"),
    ]


@pytest.mark.parametrize("issue", [
    "missing", "unknown_year", "duplicate", "period_mismatch", "wrong_currency", "bad_hash",
    "assets_total", "total_debt", "holder_equity_total", "identity", "zero_assets",
])
def test_invalid_middle_year_never_bridges_nonadjacent_debt_ratios(db, issue):
    first, middle, last = _history()[::3]
    rows = {
        "missing": [],
        "unknown_year": [middle._replace(fiscal_year=None)],
        "duplicate": [middle, middle],
        "period_mismatch": [middle._replace(period_end=date(2024, 9, 30))],
        "wrong_currency": [middle._replace(currency="USD")],
        "bad_hash": [middle._replace(row_hash="bad")],
        "identity": [_payload(middle, total_debt=301)],
        "zero_assets": [_payload(middle, assets_total=0)],
    }.get(issue, [_payload(middle, **{issue: None})])
    # Even an income report carrying identically named metrics cannot fill a balance gap.
    income = _record(2024, "income", json.loads(middle.metrics))
    _insert(db, [first, *rows, last, income])
    observed = _observe(db)
    assert observed["primary_diagnostics"]["year_end_debt_to_assets"] == [
        dict(year=2023, ratio="0.60000000", change_from_prior_year_pp=None),
        dict(year=2025, ratio="0.70000000", change_from_prior_year_pp=None),
    ]
    assert any(g["year"] == 2024 and g["source"] == q.PRIMARY and g["statement"] == "balance"
               for g in observed["gaps"])


def test_debt_ratio_uses_only_one_cutoff_visible_revision_and_never_restores_bad_corrections(db):
    latest = _history()[6]
    correction = _payload(latest, total_debt=500, holder_equity_total=500)._replace(
        revision_no=2, created_at=CUTOFF, updated_at=CUTOFF,
    )
    _insert(db, [latest, correction])
    row = _observe(db)
    assert row["primary_diagnostics"]["year_end_debt_to_assets"] == [
        dict(year=2025, ratio="0.70000000", change_from_prior_year_pp=None)
    ]
    observed = CUTOFF - timedelta(days=1)
    db.execute("""
        UPDATE fundamental.financial_statement_revision SET created_at=?, updated_at=?
        WHERE revision_no=2
    """, [observed, observed])
    revised = _observe(db)
    assert revised["primary_diagnostics"]["year_end_debt_to_assets"][0]["ratio"] == "0.50000000"
    assert revised["evidence"][0]["revision"] == 2
    seen = CUTOFF - timedelta(seconds=1)
    _insert(db, [_payload(correction, total_debt=None)._replace(
        revision_no=3, created_at=seen, updated_at=seen,
    )])
    blocked = _observe(db)
    assert blocked["status"] == "blocked"
    assert not blocked["primary_diagnostics"]["year_end_debt_to_assets"]


@pytest.mark.parametrize("profits,improving,cash", [
    ((10, -10, -10), True, "nonpositive_profit"),  # -5% to -4%
    ((10, -10, -30), False, "nonpositive_profit"),
    ((10, 0, 25), True, "nonpositive_profit"),
    ((10, 20, 25), False, "covered"),  # equal ROE
    ((10, 20, 55), True, "below_profit"),
])
def test_roe_level_change_and_cash_cover_are_independent(db, profits, improving, cash):
    _insert(db, _history(profits=profits))
    row = _observe(db, _history(peer=True, profits=profits))
    assert row["five_point_score"]["flags"]["improving_roe"] is improving
    assert row["primary_diagnostics"]["cash_coverage"]["status"] == cash


@pytest.mark.parametrize("changes,reason", [
    ({q.LONG: None}, "missing_total_non_current_liabilities_or_total_current_liabilities"),
    ({q.SHORT: 539}, "conflicting_liability_split"),
    ({q.LONG: None, q.SHORT: 701}, "invalid_liability_split"),
    ({"holder_equity_total": 0}, "invalid_balance"),
    ({"assets_total": 1001}, "balance_identity"),
    ({"non_current_nets_total": 749}, "asset_split_identity"),
])
def test_no_debt_proxy_or_broken_denominators(db, changes, reason):
    rows = _history()
    rows[6] = _payload(rows[6], **changes)
    _insert(db, rows)
    row = _observe(db, _history(peer=True))
    assert row["five_point_score"] is None
    assert "leverage" not in row["primary_diagnostics"]["latest"]
    assert any(reason in item["fields"].values() for item in row["gaps"])


def test_revisions_cutoff_and_no_stale_fallback(db):
    rows = _history()
    _insert(db, rows)
    before = _observe(db)
    new = _payload(rows[7], profit_total=51, net_profit=50)._replace(
        created_at=CUTOFF, updated_at=CUTOFF, revision_no=2
    )
    _insert(db, [new])
    assert before == _observe(db)
    moment = CUTOFF - timedelta(microseconds=1)
    db.execute("""
        UPDATE fundamental.financial_statement_revision SET created_at=?, updated_at=?
        WHERE revision_no=2
    """, [moment, moment])
    assert _observe(db)["primary_diagnostics"]["latest"]["roe"] == "0.20000000"
    db.execute("""
        UPDATE fundamental.financial_statement_revision SET row_hash='x' WHERE revision_no=2
    """)
    blocked = _observe(db)
    assert "roe" not in blocked["primary_diagnostics"]["latest"]
    assert any(g["reason"] == "invalid_statement_hash" for g in blocked["gaps"])


def test_known_bad_correction_blocks_the_earlier_value_even_when_notice_is_not_yet_due(db):
    rows = _history()
    _insert(db, rows)
    before = _observe(db)
    late = _payload(rows[7]._replace(
        report_date=AS_OF, created_at=CUTOFF, updated_at=CUTOFF, revision_no=2,
    ), net_profit=50, profit_total=51)
    _insert(db, [late])
    assert _observe(db) == before
    observed = CUTOFF - timedelta(days=2)
    db.execute("""
        UPDATE fundamental.financial_statement_revision SET created_at=?, updated_at=?
        WHERE revision_no=2
    """, [observed, observed])
    row = _observe(db)
    assert "roe" not in row["primary_diagnostics"]["latest"]
    assert row["primary_diagnostics"]["cash_coverage"] is None
    assert any(g["reason"] == "report_after_observation" and g["year"] == 2025
               and g["statement"] == "income" for g in row["gaps"])
    assert not any(e["year"] == 2025 and e["statement"] == "income" for e in row["evidence"])


def test_different_amendment_dates_are_disclosed_for_separate_annual_statements(db):
    rows = _history()
    _insert(db, rows)
    reported = date(2026, 12, 10)
    observed = CUTOFF - timedelta(days=1)
    revisions = [_payload(r._replace(
        report_date=reported, created_at=observed, updated_at=observed, revision_no=2,
    )) for r in rows[-3:]]
    _insert(db, revisions[:1])
    row = _observe(db)
    assert row["status"] == "unconfirmed" and not row["conflicts"]
    assert row["primary_diagnostics"]["latest"]["roe"] == "0.10000000"
    warning, = row["warnings"]
    assert warning["reason"] == "different_statement_announcement_dates"
    assert warning["reported"] == {
        "balance": reported, "income": rows[-2].report_date, "cash_flow": rows[-1].report_date
    }
    assert [e["revision"] for e in row["evidence"] if e["year"] == 2025] == [2, 1, 1]
    _insert(db, revisions[1:])
    assert not _observe(db)["warnings"]


def test_absent_year_missing_cash_and_incomplete_revisions_cannot_be_backfilled(db):
    rows = _history()
    rows[0] = _record(2022, "balance", json.loads(rows[0].metrics))
    rows[5] = rows[5]._replace(revision_no=2)
    _insert(db, rows)
    row = _observe(db, _history(peer=True))
    assert row["five_point_score"] is None and not row["primary_diagnostics"]["previous"]
    assert row["primary_diagnostics"]["cash_coverage"] is None
    assert {g["reason"] for g in row["gaps"]} == {"missing_at_cutoff", "invalid_revision_chain"}


def test_conflict_source_independence_and_period_identity(db):
    _insert(db, _history())
    assert _observe(db, _history())["five_point_score"] is None
    peer = _history(peer=True)
    for change in ({"batch_id": 11}, {"period_end": date(2025, 9, 30)}, {"currency": "USD"}):
        assert _observe(db, [*peer[:7], peer[7]._replace(**change)])["five_point_score"] is None
    peer[7] = _payload(peer[7], operating_income="500.01")
    row = _observe(db, peer)
    assert row["status"] == "conflict" and row["five_point_score"] is None
    assert row["conflicts"][0]["field"] == "operating_income"


@pytest.mark.parametrize("field,value", [
    ("industry", "银行Ⅱ"), ("industry", "保险Ⅱ"), ("industry", "多元金融"),
    ("industry", "证券Ⅱ"), ("industry", "综合Ⅱ"), ("industry", "unknown"),
    ("updated_at", CUTOFF), ("effective_to", AS_OF),
])
def test_no_unverified_or_financial_sector_metrics(db, field, value):
    _insert(db, _history())
    db.execute(f"UPDATE market.security_industry_history SET {field}=?", [value])
    row = _observe(db, _history(peer=True))
    assert row["status"] == "excluded" and row["five_point_score"] is None
    assert row["primary_diagnostics"] is None


@pytest.mark.parametrize("old,problem", [
    (None, "missing_or_ambiguous_industry"),
    ("银行Ⅱ", "financial_sector"),
    ("未核实", "unverified_industry"),
    ("软件开发", None),
])
def test_current_industry_never_fills_a_previous_financial_or_unobserved_period(db, old, problem):
    _insert(db, _history())
    db.execute("UPDATE market.security_industry_history SET effective_from='2026-01-01'")
    if old:
        db.execute("""
            INSERT INTO market.security_industry_history
            VALUES (?, ?, 'sw_industry_history', '2010-01-01', '2026-01-01', ?, ?)
        """, [SYMBOL, old, SEEN, SEEN])
    row = _observe(db)
    if problem:
        assert row["reason"] == problem and row["primary_diagnostics"] is None
        assert [g["classification_date"] for g in row["gaps"]] == [
            date(y, 12, 31) for y in range(2023, 2026)
        ]
    else:
        assert row["status"] == "unconfirmed"
        assert row["industry"][1]["covers"] == [AS_OF]
        db.execute("""
            UPDATE market.security_industry_history SET updated_at=? WHERE effective_to IS NOT NULL
        """, [CUTOFF])
        assert _observe(db)["reason"] == "missing_or_ambiguous_industry"


def test_overlap_limited_to_one_historical_year_still_blocks_all_industrial_metrics(db):
    _insert(db, _history())
    db.execute("""
        INSERT INTO market.security_industry_history
        VALUES (?, '白色家电', 'sw_industry_history', '2024-12-31', '2025-12-31', ?, ?)
    """, [SYMBOL, SEEN, SEEN])
    row = _observe(db)
    assert row["status"] == "excluded" and row["primary_diagnostics"] is None
    assert row["gaps"] == [{
        "classification_date": date(2024, 12, 31), "matches": 2,
        "reason": "missing_or_ambiguous_industry",
    }]


@pytest.mark.parametrize("table,reason", [
    ("security", "unverified_security_source"),
    ("security_industry_history", "unverified_industry"),
])
def test_blank_market_source_is_not_evidence(db, table, reason):
    db.execute(f"UPDATE market.{table} SET source_name='   '")
    assert _observe(db)["reason"] == reason


def test_year_rollover_never_uses_the_just_closed_year_or_falls_back_silently(db):
    seen = datetime(2025, 12, 29, tzinfo=UTC)
    for table in ("security", "security_industry_history"):
        db.execute(f"UPDATE market.{table} SET created_at=?, updated_at=?", [seen, seen])
    rows = _history()
    for i, row in enumerate(rows):
        year = row.fiscal_year - 1
        rows[i] = _payload(row._replace(
            fiscal_year=year, period_end=date(year, 12, 31), report_date=date(year+1, 4, 30),
            created_at=seen, updated_at=seen,
        ))
    _insert(db, rows)
    december = audit.audit(db, as_of=date(2025, 12, 31), symbols=[SYMBOL])
    january = audit.audit(db, as_of=date(2026, 1, 1), symbols=[SYMBOL])
    assert december["fiscal_years"] == [2022, 2023, 2024]
    assert december["results"][0]["primary_diagnostics"]["latest"]["roe"] == "0.10000000"
    assert january["fiscal_years"] == [2023, 2024, 2025]
    assert not january["results"][0]["primary_diagnostics"]["latest"]
    assert january["classification_dates"][-2:] == [date(2025, 12, 31), date(2026, 1, 1)]


def test_inexact_decimal_trap_in_calling_code_does_not_break_ratio_presentation(db):
    _insert(db, _history())
    with localcontext(prec=5) as ctx:
        ctx.traps[Inexact] = True
        assert _observe(db)["primary_diagnostics"]["latest"]["leverage"] == "0.21333333"
        assert ctx.traps[Inexact]


def test_precise_amounts_no_float_or_partial_fen():
    with localcontext(prec=6):
        assert q.line({q.CASH: Decimal("98765432198765.43")}, q.CASH).value == 9876543219876543
    for value in (False, True, 1.0, Decimal("NaN"), "Infinity", "0.001", "-100万", "1e99999"):
        with pytest.raises(q.Invalid):
            q.line({q.CASH: value}, q.CASH)


@pytest.mark.parametrize("token", [
    "1000000000000000.01", "1e999", "1e-999", "NaN", "Infinity", "-Infinity",
    '{"one":1,"one":2}', '[{"extra":1000000000000000.01}]',
])
def test_unsafe_numeric_tokens_or_duplicate_keys_fail_even_when_legacy_hash_matches(token):
    payload = '{"act_cash_flow_net":' + token + '}'
    row = _record(2025, "cash_flow", json.loads(payload))._replace(metrics=payload)
    with pytest.raises(q.Invalid, match="invalid_statement_json"):
        audit._head([row], q.PRIMARY)


def test_legacy_json_collision_does_not_change_the_decimal_calculation():
    row = _record(2025, "cash_flow", {q.CASH: 1000000000000000.0})
    bad = row._replace(metrics=row.metrics.replace("000.0", "000.01"))
    assert json.loads(row.metrics) == json.loads(bad.metrics)
    with pytest.raises(q.Invalid, match="invalid_statement_json"):
        audit._head([bad], q.PRIMARY)
    for value, fen in (("1000000000000000.01", 100000000000000001), (1.23, 123)):
        metrics, _ = audit._head([_payload(row, act_cash_flow_net=value)], q.PRIMARY)
        assert q.line(metrics, q.CASH).value == fen


def test_public_audit_rejects_future_dates_and_cannot_inject_relabelled_rows(db):
    with pytest.raises(ValueError, match="as-of"):
        audit.audit(None, as_of=date.max, symbols=[SYMBOL])
    rows = _history()
    _insert(db, rows)
    relabelled = [r._replace(source_name=q.SECONDARY, batch_id=22) for r in rows]
    with pytest.raises(TypeError, match="independent"):
        audit.audit(db, as_of=AS_OF, symbols=[SYMBOL], independent=relabelled)
    _insert(db, relabelled)
    assert _observe(db)["status"] == "blocked"


def test_reject_duplicate_or_unsupported_symbols_before_any_query():
    for symbols in ([], [SYMBOL, SYMBOL.lower()], ["688001.SH"], ["300001.SZ"]):
        with pytest.raises(ValueError, match="main-board"):
            audit.audit(None, as_of=AS_OF, symbols=symbols)


def test_current_liabilities_aliases_require_same_revision_agreement():
    balance = {"total_debt": 700, "current_liabilities": 540}
    assert q.line(balance, q.LONG) == q.Line(16000, "total_debt-current_liabilities")
    with pytest.raises(q.Invalid, match="conflicting_current_liabilities"):
        q.line({**balance, q.SHORT: 539}, q.LONG)


def test_incomplete_peer_cannot_confirm_a_full_report_even_if_five_flags_are_computable(db):
    _insert(db, _history())
    row = _observe(db, _history(peer=True)[:-1])
    assert row["primary_diagnostics"]["cash_coverage"] is not None
    assert row["status"] == "unconfirmed" and row["five_point_score"] is None
    assert row["gaps"][0]["fields"] == (q.CASH,)


def test_missing_current_debt_cannot_be_filled_from_an_earlier_balance_sheet(db):
    rows = _history()
    rows[3] = _payload(rows[3], total_current_liabilities=170)
    rows[6] = _payload(rows[6], total_non_current_liabilities=None)
    _insert(db, rows)
    row = _observe(db, _history(peer=True))
    assert "leverage" in row["primary_diagnostics"]["previous"]
    assert "leverage" not in row["primary_diagnostics"]["latest"]
    assert row["five_point_score"] is None
    assert row["gaps"][0]["year"] == 2025


def test_no_backdating_invisible_primary_or_independent_report(db):
    _insert(db, _history())
    peer = _history(peer=True)
    late = peer[7]._replace(created_at=CUTOFF, updated_at=CUTOFF)
    assert _observe(db, [*peer[:7], late, peer[-1]])["five_point_score"] is None
    db.execute("""
        UPDATE fundamental.financial_statement_revision SET report_date=?
        WHERE statement_type='income' AND fiscal_year=2025
    """, [AS_OF])
    row = _observe(db, peer)
    assert row["five_point_score"] is None
    assert row["primary_diagnostics"]["cash_coverage"] is None
    assert "roe" not in row["primary_diagnostics"]["latest"]
    assert [g["reason"] for g in row["gaps"]] == ["report_after_observation"]


def test_missing_or_corrupted_profit_has_no_proxy_and_peer_can_reconcile_derived_profit(db):
    rows = _history()
    _insert(db, rows)
    peer = _history(peer=True)
    peer[7] = _payload(peer[7], net_profit=None)
    row = _observe(db, peer)
    assert row["five_point_score"] is not None
    assert any(q.NET in e["derived"] for e in row["evidence"])
    db.execute("DELETE FROM fundamental.financial_statement_revision")
    rows[4] = _payload(rows[4], net_profit=None)
    rows[7] = _payload(rows[7], net_profit=99)
    _insert(db, rows)
    row = _observe(db, peer)
    assert row["five_point_score"] is None
    assert row["primary_diagnostics"]["roe_change_pp"] is None
    assert row["primary_diagnostics"]["cash_coverage"] is None
    assert [g["fields"][q.NET] for g in row["gaps"]] == ["missing_net_profit", "profit_identity"]


def test_overlapping_industries_and_future_security_block_classification(db):
    db.execute("""
        INSERT INTO market.security_industry_history
        SELECT * FROM market.security_industry_history
    """)
    assert _observe(db)["reason"] == "missing_or_ambiguous_industry"
    db.execute("UPDATE market.security SET updated_at=?", [CUTOFF])
    assert _observe(db)["reason"] == "missing_or_ambiguous_security"


def test_cli_only_opens_readonly_and_reports_expected_sources(db, monkeypatch, capsys):
    _insert(db, _history())

    def capture(database, *, read_only, config):
        assert database == audit.settings.metadata_db_path
        assert read_only and config["max_temp_directory_size"] == "0B"
        return db

    monkeypatch.setattr(audit.duckdb, "connect", capture)
    monkeypatch.setattr(sys, "argv", ["quality", "--symbol", SYMBOL, "--as-of", str(AS_OF)])
    audit.main()
    info = json.loads(capsys.readouterr().out)
    assert info["expected_sources"] == [q.PRIMARY, q.SECONDARY]
    assert not info["independent_projection_visible"]
    assert info["value_scope"] == "accepted_ledger_only"
    assert info["version"] == "annual_quality_v3"
    definition = info["annual_revenue_definition"]
    assert definition["source"] == q.PRIMARY and definition["field"] == q.SALES
    assert definition["statement"] == "income" and definition["period"] == "annual"
    assert definition["observations"] == 3 and definition["annual_intervals"] == 2
    assert definition["rate_unit"] == "fraction" and not definition["included_in_five_point_score"]
    assert definition["positive_base_required"] and definition["display_decimal_places"] == 8
    assert info["year_end_debt_to_assets_definition"] == {
        "source": q.PRIMARY, "statement": "balance", "ratio": "total_debt/assets_total",
        "ratio_unit": "fraction", "change_from_prior_year_pp_unit": "percentage_points",
        "included_in_five_point_score": False,
    }
    assert info["revision_basis"] == "latest_accepted_per_statement"
    assert not info["single_announcement_snapshot"]
    assert not info["provider_currency_verified"] and not info["provider_precision_verified"]
    row = info["results"][0]
    assert row["five_point_score"] is None
    assert row["security"][0]["source"] == q.PRIMARY
    assert row["security"][0]["list_date"] == "2000-01-01"
    assert row["security"][0]["delist_date"] is None
    assert row["industry"][0]["start"] == "2010-01-01" and row["industry"][0]["end"] is None
