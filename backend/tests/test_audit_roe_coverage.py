from datetime import date

import duckdb
import pytest

from scripts.research.audit_roe_coverage import _coverage, audit

AS_OF = date(2026, 12, 21)


def _rows():
    return [
        ("A", year, date(year, 9, 30), kind, date(year, 10, day), "CNY", "hithink_finance", data)
        for year in (2024, 2025, 2026)
        for kind, day, data in (
            ("income", 12, '{"net_profit": 3.3}'),
            ("balance", 13, '{"holder_equity_total": 30}'),
        )
    ]


def test_split_disclosures_require_all_three_fiscal_years():
    rows = _rows()
    result = _coverage(rows, AS_OF, 2026, 3)
    assert result["complete"] == result["with_split_disclosures"] == 1
    assert _coverage(rows[2:], AS_OF, 2026, 3)["complete"] == 0
    assert _coverage(rows[:2] + rows[4:], AS_OF, 2026, 3)["complete"] == 0
    with pytest.raises(ValueError, match="ambiguous"):
        _coverage([*rows, rows[0]], AS_OF, 2026, 3)


@pytest.mark.parametrize(
    ("index", "value"),
    [
        (2, date(2024, 6, 30)),
        (4, AS_OF),
        (4, date(2026, 11, 1)),
        (5, "USD"),
        (6, "other"),
        (7, '{"holder_equity_total": -1}'),
        (7, "{}"),
    ],
)
def test_invalid_or_late_earlier_year_cannot_complete_a_pair(index, value):
    rows = _rows()
    changed = list(rows[1])
    changed[index] = value
    rows[1] = tuple(changed)
    assert _coverage(rows, AS_OF, 2026, 3)["complete"] == 0


def test_audit_compares_same_universe_without_publishing_any_new_factor():
    with duckdb.connect() as con:
        con.execute("""
            ATTACH ':memory:' AS ctrl;
            CREATE SCHEMA ctrl.market;
            CREATE SCHEMA ctrl.factor;
            CREATE SCHEMA ctrl.fundamental;
            CREATE SCHEMA fundamental;
            CREATE TABLE ctrl.market.daily_bar AS SELECT 'A' symbol, DATE '2026-12-21' trade_date,
                'none' adjust_type, 'stock' security_type, 'trusted' quality_status,
                false is_suspect;
            CREATE TABLE ctrl.factor.factor_value (
                symbol VARCHAR, trade_date DATE, factor_name VARCHAR, factor_version VARCHAR
            );
            CREATE TABLE fundamental.financial_statement (
                symbol VARCHAR, fiscal_year INTEGER, period_end DATE, statement_type VARCHAR,
                report_date DATE, currency VARCHAR, source_name VARCHAR, metrics JSON,
                period VARCHAR, fiscal_period VARCHAR
            )
        """)
        con.executemany(
            "INSERT INTO fundamental.financial_statement VALUES (?,?,?,?,?,?,?,?,'quarterly','Q3')",
            _rows(),
        )
        con.execute("""
            CREATE TABLE ctrl.fundamental.financial_statement AS
            SELECT * FROM memory.fundamental.financial_statement WHERE fiscal_year>2024
        """)
        result = audit(con, as_of=AS_OF, year=2026, quarter=3)
        assert result["stocks"] == result["combined"]["complete"] == 1
        assert result["control"]["complete"] == result["existing_v1"] == 0
        assert result["research_only"] and not result["pit_verified"]
        assert con.execute("SELECT count(*) FROM ctrl.factor.factor_value").fetchone() == (0,)
