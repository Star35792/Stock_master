from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.services.adjustment_build import AdjustmentBuildService


def test_adjustment_build_validates_source_name() -> None:
    with pytest.raises(ValueError, match="source_name"):
        AdjustmentBuildService().rebuild_qfq(object(), source_name="")  # type: ignore[arg-type]


def test_adjustment_build_validates_version() -> None:
    with pytest.raises(ValueError, match="version"):
        AdjustmentBuildService().rebuild_qfq(object(), version="")  # type: ignore[arg-type]


@pytest.fixture
def fund_db():
    engine = create_engine("duckdb:///:memory:")
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("""
                CREATE SCHEMA market;
                CREATE TABLE market.security AS
                  SELECT '510300.SH' AS symbol, 'etf' AS security_type;
                CREATE TABLE market.trading_calendar AS
                  SELECT 'SH' AS exchange, true AS is_open,
                         unnest([DATE '2025-06-17', DATE '2025-06-18']) AS trade_date;
                CREATE TABLE market.daily_bar AS
                  SELECT s.*, t.trade_date, 'none' AS adjust_type, 'trusted' AS quality_status,
                         false AS is_suspect, CASE WHEN day(trade_date)=17 THEN 3.989
                                                 ELSE 3.904 END AS close
                  FROM market.security s CROSS JOIN market.trading_calendar t;
                CREATE TABLE market.corporate_action AS
                  SELECT '510300.SH' AS symbol, '510300_fund_notice_reconciled' AS source_name,
                         'cash_dividend' AS action_type, 0.088 AS cash_dividend,
                         DATE '2025-06-17' AS record_date, DATE '2025-06-18' AS ex_date,
                         DATE '2025-06-20' AS payment_date, NULL AS bonus_share_ratio,
                         NULL AS transfer_share_ratio, NULL AS rights_issue_ratio,
                         NULL AS split_ratio, NULL AS rights_issue_price;
                CREATE TABLE market.adjustment_factor (
                    symbol VARCHAR, trade_date DATE, adjust_type VARCHAR, source_name VARCHAR,
                    version VARCHAR, factor DECIMAL(24,10), quality_status VARCHAR,
                    release_id VARCHAR, updated_at TIMESTAMP,
                    UNIQUE (symbol, trade_date, adjust_type, source_name, version)
                )
            """)
        with Session(engine) as db:
            yield db
    finally:
        engine.dispose()


def test_reconciled_fund_cash_distribution_once_and_only_for_production(fund_db):
    service = AdjustmentBuildService()
    for _ in range(2):
        assert service.rebuild_qfq(fund_db).factor_rows == 2
    factors = text("SELECT factor FROM market.adjustment_factor WHERE source_name=:src "
                   "ORDER BY trade_date")
    ratio = (Decimal("3.901") / Decimal("3.989")).quantize(Decimal("0.0000000001"))
    assert fund_db.scalars(factors, {"src": "hithink_finance_dump"}).all() == [ratio, 1]
    service.rebuild_qfq(fund_db, source_name="custom")
    assert fund_db.scalars(factors, {"src": "custom"}).all() == [1, 1]


@pytest.mark.parametrize("cutoff", [date(2025, 6, 17), date(2025, 6, 19)])
def test_rejects_quotes_outside_requested_cutoff(fund_db, cutoff):
    with pytest.raises(ValueError, match="QFQ cutoff mismatch"):
        AdjustmentBuildService().rebuild_qfq(fund_db, target_date=cutoff)
    assert fund_db.scalar(text("SELECT count(*) FROM market.adjustment_factor")) == 0


def test_fund_uses_validated_record_date_even_with_stray_non_session_quote(fund_db):
    for stmt in (
        "UPDATE market.trading_calendar SET trade_date='2025-06-16' WHERE day(trade_date)=17",
        "UPDATE market.corporate_action SET record_date='2025-06-16'",
        "INSERT INTO market.daily_bar SELECT * REPLACE (DATE '2025-06-16' AS trade_date) "
        "FROM market.daily_bar WHERE day(trade_date)=17",
        "UPDATE market.daily_bar SET close=9.999 WHERE day(trade_date)=17",
    ):
        fund_db.execute(text(stmt))
    AdjustmentBuildService().rebuild_qfq(fund_db, target_date=date(2025, 6, 18))
    actual = fund_db.scalar(text(
        "SELECT factor FROM market.adjustment_factor WHERE trade_date='2025-06-16'"
    ))
    assert actual == (Decimal("3.901") / Decimal("3.989")).quantize(Decimal("0.0000000001"))


@pytest.mark.parametrize("change", [
    "UPDATE market.corporate_action SET payment_date=NULL",
    "UPDATE market.corporate_action SET source_name='unknown'",
    "UPDATE market.corporate_action SET record_date=ex_date",
    "UPDATE market.daily_bar SET is_suspect=true",
    "DELETE FROM market.daily_bar WHERE day(trade_date)=17",
    "INSERT INTO market.corporate_action SELECT * FROM market.corporate_action",
    "DELETE FROM market.security",
])
def test_unverified_fund_distributions_cannot_publish(fund_db, change):
    fund_db.execute(text(change))
    with pytest.raises(ValueError, match="unverified ETF"):
        AdjustmentBuildService().rebuild_qfq(fund_db)
    assert fund_db.scalar(text("SELECT count(*) FROM market.adjustment_factor")) == 0
