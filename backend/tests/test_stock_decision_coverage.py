from datetime import date, timedelta

import duckdb

from scripts.research.audit_stock_decision_coverage import audit


def test_next_open_allows_a_known_late_close_and_rejects_a_late_raw_revision() -> None:
    base = date(2026, 9, 1)
    days = [base + timedelta(days=i) for i in range(22)]
    review = days[20]
    with duckdb.connect(":memory:") as db:
        db.execute("""
            CREATE SCHEMA market;
            CREATE SCHEMA raw;
            CREATE TABLE market.trading_calendar (exchange VARCHAR, trade_date DATE, is_open BOOL);
            CREATE TABLE market.daily_bar (
                symbol VARCHAR, trade_date DATE, adjust_type VARCHAR, security_type VARCHAR,
                quality_status VARCHAR, is_suspect BOOL, open DECIMAL, high DECIMAL, low DECIMAL,
                close DECIMAL, amount DECIMAL, volume DECIMAL, special_treatment_status VARCHAR,
                limit_up DECIMAL, limit_down DECIMAL, created_at TIMESTAMPTZ, updated_at TIMESTAMPTZ
            );
            CREATE TABLE raw.daily_bar (
                symbol VARCHAR, trade_date DATE, adjust_type VARCHAR,
                open DECIMAL, high DECIMAL, low DECIMAL, close DECIMAL,
                amount DECIMAL, volume DECIMAL, imported_at TIMESTAMPTZ,
                special_treatment_status VARCHAR, limit_up DECIMAL, limit_down DECIMAL
            );
            CREATE TABLE market.valuation_snapshot (
                symbol VARCHAR, trade_date DATE, close DECIMAL, pe_ttm DECIMAL, pb DECIMAL,
                created_at TIMESTAMPTZ, updated_at TIMESTAMPTZ
            );
        """)
        db.executemany("INSERT INTO market.trading_calendar VALUES ('SH', ?, TRUE)",
                       [[x] for x in days])
        values = [[day, f"{day} {21 if day == review else 16}:00:00+08:00"] for day in days[:21]]
        db.executemany("""
            INSERT INTO raw.daily_bar VALUES (
                '600000.SH', ?, 'none', 10, 11, 9, 10, 100, 10, ?, NULL, NULL, NULL
            )
        """, values)
        db.execute("""
            INSERT INTO market.daily_bar
            SELECT symbol, trade_date, adjust_type, 'stock', 'trusted', FALSE, open, high, low,
                   close, amount, volume, 'normal', 11, 9, imported_at, imported_at
            FROM raw.daily_bar
        """)
        first = audit(db, review, review)[0]
        assert first["lookback_ready_evening"] == 0
        assert first["lookback_ready_preopen"] == 1
        assert first["also_has_stored_state_and_price_band"] == 1
        assert first["also_has_matching_raw_state_and_price_band"] == 0

        db.execute("UPDATE raw.daily_bar SET special_treatment_status='normal', "
                   "limit_up=11, limit_down=9 WHERE trade_date=?", [review])
        assert audit(db, review, review)[0]["also_has_matching_raw_state_and_price_band"] == 1

        db.execute("UPDATE raw.daily_bar SET imported_at = ? WHERE trade_date = ?",
                   [f"{days[-1]} 09:16:00+08:00", days[5]])
        late = audit(db, review, review)[0]
        assert late["exact_raw_match_before_next_open"] == 1
        assert late["lookback_ready_preopen"] == 0
