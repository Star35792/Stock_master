from datetime import date, timedelta
from decimal import Decimal as D

import duckdb
import pytest

from app.repositories import industry_monitoring as repo
from app.services.industry_monitoring import crowding, styles

START = date(2024, 1, 1)


def test_classification_uses_half_open_intervals_and_consecutive_days(monkeypatch):
    monkeypatch.setattr(
        repo, "valuation_join", lambda tag: "LEFT JOIN (SELECT 100.0 AS free_shares_a) v ON true"
    )
    with duckdb.connect() as db:
        db.execute("""
            CREATE SCHEMA market;
            CREATE TABLE market.trading_calendar AS
                SELECT DATE '2024-01-01'+i::INT trade_date,'SH' exchange,true AS is_open
                FROM range(64) t(i);
            CREATE TABLE market.daily_bar AS
                SELECT trade_date,'600000.SH' symbol, dayofyear(trade_date)::DECIMAL AS close,
                       10.0 AS amount,2.0 AS volume,NULL::DECIMAL AS turnover_rate,
                       'stock' AS security_type,'none' AS adjust_type,'trusted' AS quality_status,
                       false AS is_suspect,false AS is_suspended
                FROM market.trading_calendar;
            CREATE TABLE market.security_industry_history AS
                SELECT '600000.SH' symbol,'sw_industry_history' source_name,
                       'old' industry, DATE '2024-01-01' effective_from,
                       DATE '2024-01-21' effective_to;
            INSERT INTO market.security_industry_history VALUES
                ('600000.SH','sw_industry_history','new','2024-01-21',NULL),
                ('600000.SH','current_label_backfill','bad','2024-01-01',NULL);
        """)
        rows = repo.industry_days(db, "fixture", START, START + timedelta(days=60))
        assert rows[19].industry == "old" and rows[19].samples20 == 0
        assert rows[20].industry == "new" and rows[20].positive20 == 1
        assert rows[60].return_sum60 == 60 * 10**8
        db.execute("UPDATE market.daily_bar SET is_suspended=true WHERE dayofyear(trade_date)=50")
        rows = repo.industry_days(db, "fixture", START, START + timedelta(days=60))
        assert rows[-1].samples20 == rows[-1].samples60 == 0
        db.execute("UPDATE market.security_industry_history SET effective_to=NULL")
        with pytest.raises(ValueError, match="Overlapping"):
            repo.industry_days(db, "fixture", START, START + timedelta(days=60))


def test_market_denominator_includes_unmapped_and_rank_needs_every_day():
    days = [START + timedelta(days=i) for i in range(250)]
    data = [
        repo.IndustryDay(day, label, 300, D(i + 1), D(i + 1), D(1000), 299, 0, 300, i, 300, 1)
        for i, day in enumerate(days)
        for label in ["sector"]
    ] + [repo.IndustryDay(day, None, 1, D(100), None, None, 0, 0, 0, 0, 0, None) for day in days]
    report = crowding(days, data, D(".8"))
    assert report["unmapped"] == 1
    group = report["industries"][0]
    assert group["flagged"] and group["score"] == 1
    assert group["incomplete_turnover_days"] == 250
    assert group["metrics"]["amount_share"] == D(250) / 350
    assert crowding(days, data[1:], D(".8"))["industries"][0]["score"] is None
    assert crowding(days[:-1], data, D(".8"))["ranked"] == 0


def test_style_comparison_uses_requested_price_endpoints_only():
    end = START + timedelta(days=20)
    rows = [
        ("000058.SH", START, D(10)),
        ("000058.SH", end, D(12)),
        ("000057.SH", START, D(20)),
        ("000057.SH", end, D(21)),
    ]
    report = styles(rows, START, end)
    assert report["value_minus_growth"]["spread"] == D(".15")
    assert report["super_large_minus_small"]["spread"] is None
