from datetime import date, datetime, time, timedelta

import duckdb
import pytest

from scripts.research import audit_stock_decision_coverage as research
from scripts.research.audit_stock_decision_coverage import SHANGHAI, audit, reconstruct_candidates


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


def test_candidate_reconstruction_clips_inputs_to_observation_and_next_open(monkeypatch):
    now = datetime(2026, 11, 28, 12, 0, tzinfo=SHANGHAI)
    earlier_signal, new_signal, future_signal = (
        date(2026, 9, 23), date(2026, 11, 27), date(2026, 11, 30),
    )
    earlier_open, new_open, future_open = date(2026, 9, 24), date(2026, 11, 30), date(2026, 12, 1)
    audit_rows = [
        {"trade_date": signal, "earliest_next_open": start, "lookback_ready_preopen": windows}
        for signal, start, windows in (
            (earlier_signal, earlier_open, 12), (new_signal, new_open, 8),
            (future_signal, future_open, 4), (date(2026, 11, 26), new_signal, 0),
        )
    ]
    calls = []

    def mocked_freeze(connection, execution, as_of):
        calls.append((execution, as_of))
        return {
            "complete_price_sources": 2, "complete_with_chronological_selected_raw": 0,
            "selected_raw_first_seen_after_market_update": 3, "ranked_price_candidates": 2,
            "candidates": [{"valuation_inputs": []}, {"valuation_inputs": [{"id": 8}]}],
        }

    monkeypatch.setattr(research, "freeze", mocked_freeze)
    rows = reconstruct_candidates(None, audit_rows, observed_at=now)
    assert calls == [
        (earlier_open, datetime.combine(earlier_open, time(9, 14, 59, 999999), SHANGHAI)),
        (new_open, now),
    ]
    assert [row["signal_date"] for row in rows] == [earlier_signal, new_signal]
    assert rows[0]["exact_price_match_windows_preopen"] == 12
    assert rows[0]["selected_raw_chronological_windows"] == 0
    assert rows[0]["market_valuation_candidates"] == 1
    with pytest.raises(ValueError, match="aware observation timestamp"):
        reconstruct_candidates(None, [], observed_at=now.replace(tzinfo=None))
