from datetime import date
from decimal import Decimal

import duckdb
import pytest

from scripts.research.study_breakout_tail import _Candidate, _concentration, _match, _paired, study


@pytest.fixture
def market():
    with duckdb.connect() as connection:
        connection.execute("""
            CREATE SCHEMA market;
            CREATE TABLE market.trading_calendar AS
            SELECT exchange, DATE '2020-01-01' + seq::INT - 1 AS trade_date, true AS is_open
            FROM range(1, 101) AS days(seq), (VALUES ('SH'), ('SZ')) AS venues(exchange);
            CREATE TABLE market.daily_bar AS
            SELECT IF(stock = 0, '000300.SH', (600000 + stock) || '.SH') AS symbol,
                   CASE WHEN stock = 0 THEN 'index' ELSE 'stock' END AS security_type,
                   DATE '2020-01-01' + seq::INT - 1 AS trade_date,
                   'trusted' AS quality_status, 'none' AS adjust_type, false AS is_suspect,
                   false AS is_suspended, NULL::VARCHAR AS special_treatment_status,
                   50000000 AS amount, IF(stock = 8 AND seq = 31, 150, 100) AS volume,
                   IF(stock = 1 AND seq = 32, 110, 100) AS open,
                   CASE WHEN stock = 0 THEN IF(seq IN (31, 50, 71), 102, 100)
                        WHEN seq = 31 THEN 100 + stock
                        WHEN seq = 36 THEN 105
                        WHEN seq = 51 AND stock = 5 THEN 120
                        ELSE 100 END AS close,
                   121 AS high, 95 AS low, 110 AS limit_up, NULL::INT AS limit_down
            FROM range(1, 101) AS days(seq), range(9) AS securities(stock);
            CREATE TABLE market.prices_qfq AS
            SELECT symbol, trade_date, security_type, open::DECIMAL(38,14) AS open,
                   close::DECIMAL(38,14) AS close, 1 AS qfq_factor FROM market.daily_bar;
        """)
        yield connection


def test_lock_before_entry_and_label_by_market_session(market):
    market.execute("""
        UPDATE market.daily_bar SET is_suspended = true
        WHERE (symbol = '600002.SH' AND trade_date = '2020-02-01')
           OR (symbol = '600003.SH' AND trade_date = '2020-02-20')
           OR (symbol = '600004.SH' AND trade_date = '2020-02-03');
        UPDATE market.prices_qfq SET qfq_factor = 2
        WHERE symbol = '600005.SH' AND trade_date = '2020-02-03';
    """)
    report = study(market)
    assert market.execute("""
        SELECT pick, mild, outcome, continuous FROM events WHERE seq = 31 ORDER BY symbol
    """).fetchall() == [
        (True, True, "up_limit", True),
        (True, True, "missing_open", False),
        (True, True, "missing_close", False),
        (True, True, "measured", False),
        (True, True, "measured", False),
        (False, True, "measured", True),
        (False, True, "measured", True),
        (False, False, "measured", True),
    ]
    assert report["eligible_signal_dates"] == 60
    assert report["late_start"] == date(2020, 3, 3)
    assert report["purged_early_regime_days"] == 1
    assert report["paired"]["early"]["top5"]["tail_rate"] == Decimal("0.5")
    assert report["paired"]["early"]["top5"]["mean"] == Decimal("0.10")
    assert report["paired"]["early"]["pool"]["events"] == 5
    assert report["continuous"]["early"]["paired_days"] == 0
    assert report["top5_per_event"]["tail_mean_first_5"] == Decimal("0.05")
    assert report["top5_per_event"]["tail_mean_last_15"] == Decimal("0.15")
    assert report["tail_context"]["beat_pool_by_20pp"] == 0
    assert report["prior_range"]["early"]["pairs"] == 2
    assert report["prior_range"]["early"]["distinct_matches_by_date"] == 1
    assert not report["screen_pass"]


def test_no_rolling_across_missing_history(market):
    market.execute("""
        DELETE FROM market.daily_bar WHERE trade_date = '2020-01-15' AND symbol = '600002.SH';
        UPDATE market.daily_bar SET high = low
        WHERE trade_date = '2020-02-01' AND symbol = '600003.SH';
        UPDATE market.daily_bar SET limit_down = close
        WHERE trade_date = '2020-02-20' AND symbol = '600005.SH';
    """)
    report = study(market)
    assert report["mark_blocked"]["early"]["top5"]["events"] == 3
    assert report["paired"]["early"]["top5"]["events"] == 2
    assert market.execute("SELECT count(*) FROM events WHERE seq = 31").fetchone() == (7,)
    assert market.execute("""
        SELECT outcome FROM events WHERE seq = 31 AND symbol IN ('600003.SH', '600005.SH')
        ORDER BY symbol
    """).fetchall() == [("flat_entry",), ("down_limit",)]


def test_missing_band_boundaries_and_downside(market):
    market.execute("""
        UPDATE market.daily_bar SET limit_up = NULL WHERE symbol = '600002.SH';
        UPDATE market.prices_qfq SET open = 102 * 1.095
        WHERE symbol = '600002.SH' AND trade_date = '2020-02-01';
        UPDATE market.prices_qfq SET close = 90.50
        WHERE symbol = '600003.SH' AND trade_date = '2020-02-20';
        UPDATE market.prices_qfq SET close = 80
        WHERE symbol = '600004.SH' AND trade_date IN ('2020-02-19', '2020-02-20');
    """)
    report = study(market)
    assert market.execute("""
        SELECT outcome FROM events WHERE seq = 31 AND symbol IN ('600002.SH', '600003.SH')
        ORDER BY symbol
    """).fetchall() == [("up_limit",), ("down_limit",)]
    sample = report["prior_range"]["early"]["top5"]
    assert sample["crash_rate"] == Decimal("0.5")
    assert sample["tail_rate"] == Decimal("0.5")
    assert sample["mean"] == sample["middle_contribution"] == 0


def test_nearest_range_match_before_outcomes():
    candidates = [
        _Candidate("600001.SH", 5, True, True, 1, False, False),
        _Candidate("600002.SH", 6, False, False, None, None, None),
        _Candidate("600003.SH", 4, False, True, 2, False, False),
    ]
    count, groups = _match(candidates)
    assert count == 1 and not groups["top5"]
    assert groups["other_mild"] == candidates[-1:]


def test_reject_duplicate_stock_session(market):
    market.execute("""
        INSERT INTO market.daily_bar SELECT * FROM market.daily_bar WHERE symbol = '600001.SH'
    """)
    with pytest.raises(ValueError, match="Duplicate stock session"):
        study(market)


def test_same_day_pairing_and_tail_decomposition():
    paired = _paired({
        1: {"top5": [1, 20000000, 1, 20000000], "other_mild": [1, 0, 0, 0],
            "pool": [2, 20000000, 1, 20000000]},
        2: {"top5": [5, -10000000, 0, 0], "other_mild": [9, 0, 0, 0],
            "pool": [14, -10000000, 0, 0]},
        3: {"top5": [1, 100000000, 1, 100000000]},
    }, [1, 2, 3, 4])
    assert paired["paired_days"] == 2
    assert paired["days_with_top5"] == 3
    assert paired["top5"]["mean"] == Decimal("0.09")
    assert paired["top5_after_50bp"] == Decimal("0.085")
    assert paired["joint_positive"]
    diff = paired["vs_other_mild"]
    assert diff["tail_contribution"] + diff["rest_contribution"] == diff["mean"]
    missing = _concentration([(date(2020, 1, 1), "600001.SH", 20000000, None, True)])
    assert missing["tail_with_day5"] == 0
    assert missing["tail_mean_last_15"] is None
