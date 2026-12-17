"""Exercise the real screening query and its Decimal gates in memory."""

from datetime import UTC, date, datetime
from decimal import Decimal, localcontext

import duckdb
import pytest

from app.services.value_investing_screen import (
    ValueInvestingScreenService,
    _cagr_3y,
    _quarterly_profit,
    _quarterly_review,
)
from app.strategies.value_investing import ValueInvestingParams, evaluate
from scripts.research.screen_value_investing import _review_rows, _summary_markdown

TARGET = date(2026, 12, 10)
PARAMS = ValueInvestingParams(
    required_margin=Decimal("0.30"),
    min_roe_3y=Decimal("0.08"),
    min_revenue_cagr_3y=Decimal("0.12"),
    min_net_profit_cagr_3y=Decimal("0.15"),
    decline_streak_years=2,
    max_debt_ratio_rise_3y=Decimal("0.10"),
)


@pytest.fixture
def market():
    # Exactly 12% and 15% CAGR, ROE below 8%, leverage rising exactly 10pp.
    with duckdb.connect(":memory:") as db:
        db.execute("""
            CREATE SCHEMA market;
            CREATE SCHEMA research;
            CREATE SCHEMA fundamental;
            ATTACH ':memory:' AS ctrl;
            CREATE SCHEMA ctrl.fundamental;
            CREATE TABLE market.security AS SELECT '601799.SH' AS symbol,
                'fixture' AS name, 'equipment' AS industry, 'stock' AS security_type,
                DATE '2010-01-01' AS list_date, NULL::DATE AS delist_date, true AS is_active,
                'normal' AS special_treatment_status;
            CREATE TABLE market.trading_calendar AS
                SELECT DATE '2026-12-10' - i::INT AS trade_date, true AS is_open, exchange
                FROM range(21) t(i) CROSS JOIN (VALUES ('SH'), ('SZ'), ('BJ')) s(exchange);
            CREATE TABLE market.daily_bar AS
                SELECT '601799.SH' AS symbol, 'stock' AS security_type, trade_date, 10.00 AS close,
                       50000000.00 AS amount, 100 AS volume, false AS is_suspended,
                       'trusted' AS quality_status, 'none' AS adjust_type, false AS is_suspect
                FROM market.trading_calendar WHERE exchange='SH';
            CREATE TABLE research.valuation_history AS
                SELECT '601799.SH' AS symbol, DATE '2026-12-10' - i::INT AS trade_date,
                       10.00 AS close, 10.00 AS pe_ttm, 1.50 AS pb_mrq, 1000000 AS total_shares
                FROM range(500) t(i);
            CREATE TABLE market.corporate_action(symbol VARCHAR, ex_date DATE, action_type VARCHAR);
            CREATE TABLE fundamental.financial_indicator(
                symbol VARCHAR, report VARCHAR, indicator_name VARCHAR, value DECIMAL(18,4));
            CREATE TABLE ctrl.fundamental.financial_statement AS
                SELECT row_number() OVER () AS id, '601799.SH' AS symbol, statement_type,
                       period_end, period_end + 30 AS report_date,
                       json_object('operating_income', revenue, 'parent_holder_net_profit', profit,
                                   'act_cash_flow_net', 2000000, 'assets_total', 30000000,
                                   'holder_equity_total', equity) AS metrics
                FROM (VALUES
                    (DATE '2022-12-31', 10000000, 1000000, 21000000),
                    (DATE '2023-12-31', 11000000, 1300000, 18000000),
                    (DATE '2024-12-31', 12000000, 1400000, 18000000),
                    (DATE '2025-12-31', 14049280, 1520875, 18000000),
                    (DATE '2025-09-30', 10000000, 1000000, 18000000),
                    (DATE '2026-09-30', 10000000, 1000000, 18000000)
                ) t(period_end, revenue, profit, equity)
                CROSS JOIN (VALUES ('income'), ('cash_flow'), ('balance')) s(statement_type);
        """)
        yield db


def _row(db):
    service = ValueInvestingScreenService.__new__(ValueInvestingScreenService)
    evidence, _ = service._build_evidence(db, target=TARGET, params=PARAMS)
    assert len(evidence) == 1
    return evaluate(evidence[0], PARAMS)


def test_exact_boundaries_and_governance_are_distinct(market, monkeypatch):
    row = _row(market)
    assert row["status"] == "qualified"
    assert row["metrics"]["quality"]["roe_3y"] == Decimal(4220875) / 54000000
    trend = row["metrics"]["trend"]
    assert trend["revenue_cagr_3y"] == Decimal("0.12")
    assert trend["net_profit_cagr_3y"] == Decimal("0.15")
    assert trend["debt_ratio_change_3y"] == Decimal("0.10")

    service = ValueInvestingScreenService.__new__(ValueInvestingScreenService)
    monkeypatch.setattr(service, "_connect", market.cursor)
    monkeypatch.setattr(service, "_definition", lambda db: ("value_investing_margin", "v3", PARAMS))
    monkeypatch.setattr(service, "_target_date", lambda db, as_of: as_of)
    report = service.run(as_of=TARGET)
    assert report["snapshot_hash"] == service.run(as_of=TARGET)["snapshot_hash"]
    assert report["growth_path_audit"]["shortlist_count"] == 1
    assert report["growth_path_audit"]["active_shortlist_count"] == 0
    markdown = _summary_markdown(report)
    assert "治理否决后保留 0 只" in markdown
    assert "治理后优先名单为空" in markdown
    assert "单季缺证据" in markdown
    review = _review_rows(report, ["outside"])
    assert review["601799.SH"]["vetoed_in_report"]
    assert review["outside"]["status"] == "outside_universe"


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("DELETE FROM market.daily_bar WHERE trade_date='2026-12-09'", "liquidity_window_missing"),
        (
            "INSERT INTO market.daily_bar SELECT * FROM market.daily_bar "
            "WHERE trade_date='2026-12-09'",
            "liquidity_window_missing",
        ),
        (
            "INSERT INTO market.daily_bar SELECT * FROM market.daily_bar "
            "WHERE trade_date='2026-12-10'",
            "trusted_quote_missing",
        ),
        (
            "UPDATE ctrl.fundamental.financial_statement SET metrics='{}' "
            "WHERE period_end='2023-12-31' AND statement_type='cash_flow'",
            "three_year_operating_cash_flow_missing",
        ),
        (
            "UPDATE ctrl.fundamental.financial_statement SET report_date='2026-12-11' "
            "WHERE period_end='2025-12-31' AND statement_type='balance'",
            "debt_ratio_change_missing",
        ),
        (
            "UPDATE ctrl.fundamental.financial_statement SET metrics='{}' "
            "WHERE period_end='2024-12-31' AND statement_type='income'",
            "three_year_window_incomplete",
        ),
    ],
)
def test_partial_or_not_yet_disclosed_evidence_blocks(market, change, reason):
    market.execute(change)
    row = _row(market)
    assert row["status"] == "blocked"
    assert reason in row["blocking_reasons"]


@pytest.mark.parametrize(("last", "floor"), [(1404928, "0.12"), (1520875, "0.15")])
def test_nearby_growth_rates_are_not_rounded_into_passes(last, floor):
    base = Decimal("1000000")
    assert _cagr_3y(base, Decimal(last) - Decimal("0.01")) < Decimal(floor)
    assert _cagr_3y(base, Decimal(last) + Decimal("0.01")) > Decimal(floor)


def test_growth_threshold_uses_fixed_precision_independent_of_caller():
    with localcontext() as ctx:
        ctx.prec = 8
        base = Decimal("6000000000000000000000.000000")
        last = Decimal("8429567999999999999999.999999")
        assert _cagr_3y(base, last) < Decimal("0.12")


def test_quarter_uses_only_disclosed_matching_periods_without_changing_gates(market):
    market.execute("""
        INSERT INTO ctrl.fundamental.financial_statement VALUES
            (51, '601799.SH', 'income', '2025-06-30', '2025-08-01',
             '{"parent_holder_net_profit":500000}'),
            (52, '601799.SH', 'income', '2026-06-30', '2026-08-01',
             '{"parent_holder_net_profit":750000}'),
            (53, '601799.SH', 'income', '2026-06-30', '2026-12-11',
             '{"parent_holder_net_profit":10000}');
    """)
    service = ValueInvestingScreenService.__new__(ValueInvestingScreenService)
    row = _row(market)
    assert row["status"] == "qualified"
    data = row["metrics"]["quarterly_profit"]
    assert data["period_end"] == "2026-09-30"
    assert data["report_dates"]["2026-06-30"] == "2026-08-01"
    assert data["cumulative"]["yoy"] == 0
    assert data["quarter"]["yoy"] == Decimal("-0.5")
    assert data["quarter"]["declined"]
    evidence, _ = service._build_evidence(market, target=TARGET, params=PARAMS)
    summary = _quarterly_review(evidence)
    assert summary["periods"]["2026-09-30"]["quarter_declined_only"] == 1
    market.execute("""
        DELETE FROM ctrl.fundamental.financial_statement
        WHERE period_end = '2025-12-31' AND statement_type = 'income'
    """)
    row = _row(market)
    assert "ttm_net_profit_missing" in row["blocking_reasons"]
    assert row["metrics"]["quarterly_profit"] == data
    assert _review_rows({"rows": [row]}, ["601799.SH"])["601799.SH"]["quarterly_profit"] == data
    earlier, _ = service._build_evidence(market, target=date(2026, 10, 1), params=PARAMS)
    assert earlier[0].quarterly_profit["period_end"] == "2026-06-30"


@pytest.mark.parametrize(
    ("quarter", "preceding"),
    [("06-30", "03-31"), ("09-30", "06-30"), ("12-31", "09-30")],
)
def test_exact_prior_quarter_end_and_nonpositive_base(quarter, preceding):
    def period(year, md, profit):
        day = date.fromisoformat(f"{year}-{md}")
        return {"period_end": day, "report_date": day, "profit": Decimal(profit)}

    rows = [
        period(2026, quarter, 60), period(2025, quarter, 50),
        period(2026, preceding, 80), period(2025, preceding, 55),
    ]
    comparison = _quarterly_profit(rows)
    assert comparison["cumulative"]["yoy"] == Decimal("0.2")
    assert comparison["quarter"] == {
        "current": -20, "prior": -5, "yoy": None, "declined": True, "reason": "nonpositive_base"
    }
    missing = _quarterly_profit(rows[:-1])
    assert missing["quarter"]["reason"] == "missing"
    assert missing["quarter"]["declined"] is None
    assert missing["cumulative"] == comparison["cumulative"]


def test_first_quarter_can_turn_to_loss_and_is_not_differenced():
    rows = [
        {"period_end": date(year, 3, 31), "report_date": date(year, 4, 30), "profit": profit}
        for year, profit in [(2025, Decimal(10)), (2026, Decimal(-2))]
    ]
    profit = _quarterly_profit(rows)
    assert profit["quarter"] == profit["cumulative"]
    assert profit["quarter"]["yoy"] == Decimal("-1.2")
    assert _quarterly_profit(None) is None


def test_latest_stock_session_ignores_partial_calendar_etf_and_suspect(market, monkeypatch):
    now = datetime(2026, 12, 14, tzinfo=UTC)

    class Clock:
        @staticmethod
        def now(tz):
            return now.astimezone(tz)

    monkeypatch.setattr("app.services.value_investing_screen.datetime", Clock)
    service = ValueInvestingScreenService.__new__(ValueInvestingScreenService)
    market.execute("""
        INSERT INTO market.trading_calendar
        SELECT DATE '2026-12-11' + i::INT, i = 0, exchange
        FROM range(4) t(i) CROSS JOIN (VALUES ('SH'), ('SZ'), ('BJ')) s(exchange);
        INSERT INTO market.daily_bar
        SELECT * REPLACE (DATE '2026-12-11' AS trade_date, 'etf' AS security_type)
        FROM market.daily_bar WHERE trade_date='2026-12-10';
        INSERT INTO market.daily_bar
        SELECT * REPLACE (DATE '2026-12-11' AS trade_date, true AS is_suspect)
        FROM market.daily_bar WHERE trade_date='2026-12-10';
    """)
    assert service._target_date(market, as_of=None) == TARGET
    status = service._price_freshness(market, target=TARGET, now=now)
    assert status["status"] == "stale"
    assert status["expected_trade_date"] == "2026-12-11"
    assert status["later_open_dates"] == ["2026-12-11"]
    market.execute("UPDATE market.daily_bar SET is_suspect = false")
    market.execute(
        "INSERT INTO market.daily_bar SELECT * FROM market.daily_bar "
        "WHERE trade_date='2026-12-11' AND security_type='stock'"
    )
    monkeypatch.setattr(service, "_connect", market.cursor)
    monkeypatch.setattr(service, "_definition", lambda db: ("value_investing_margin", "v3", PARAMS))
    with pytest.raises(ValueError, match="no unique trusted stock close on 2026-12-11"):
        service.run()
    market.execute(
        "DELETE FROM market.trading_calendar WHERE exchange='BJ' AND trade_date='2026-12-11'"
    )
    assert service._target_date(market, as_of=None) == TARGET
    assert service._price_freshness(market, target=TARGET, now=now)["status"] == "unknown"
    market.execute("INSERT INTO market.trading_calendar VALUES ('2026-12-11', true, 'BJ')")
    market.execute("DELETE FROM market.daily_bar WHERE trade_date='2026-12-11'")
    report = service.run()
    assert report["price_freshness"]["status"] == "stale"
    assert report["coverage"]["stock_close_count"] == 1
    assert "行情滞后" in _summary_markdown(report)
