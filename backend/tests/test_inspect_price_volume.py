import json
from contextlib import nullcontext
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import Mock

import duckdb
import pytest

from app.factors.price_volume_structure import LOOKBACK
from app.repositories.market import price_volume_window
from app.services.price_volume_structure import inspect_close
from scripts.factors import inspect_price_volume as cli

DAY = date(2026, 12, 21)


@pytest.fixture
def market():
    with duckdb.connect(":memory:") as con:
        con.execute("""
            CREATE SCHEMA market;
            CREATE SCHEMA lake;
            CREATE TABLE lake.release AS
                SELECT dataset, release_id, true is_active, 'trusted' quality_status,
                       CASE WHEN dataset='curated.prices_qfq' THEN 'adjusted-v1' END
                           AS parent_release_id,
                       DATE '2026-01-01' min_date, DATE '2026-12-21' max_date
                FROM (VALUES ('curated.prices_qfq','curated-v1'),
                             ('market.daily_bar_qfq','adjusted-v1')) t(dataset, release_id);
            CREATE TABLE market.trading_calendar AS
                SELECT 'SH' exchange, DATE '2026-12-21' - i::INT trade_date, true is_open
                FROM range(-1, 30) r(i);
            CREATE TABLE market.daily_bar AS
                SELECT '600036.SH' symbol, trade_date, 'stock' security_type,
                       'none' adjust_type, 'trusted' quality_status, false is_suspect,
                       false is_suspended, 22.0 high, 18.0 low, 20.0 AS close, 100.0 volume,
                       'test' source_name, row_number() OVER (ORDER BY trade_date) selected_raw_id
                FROM market.trading_calendar;
            CREATE TABLE market.adjustment_factor AS
                SELECT symbol, trade_date, 'qfq' adjust_type, 'trusted' quality_status,
                       'hithink_finance_dump' source_name, 'v1' AS version,
                       0.5 factor, 'adjusted-v1' release_id
                FROM market.daily_bar;
            CREATE TABLE market.prices_qfq AS
                SELECT symbol, trade_date, security_type, 11.0 high, 9.0 low,
                       10.0 AS close, volume, 0.5 qfq_factor FROM market.daily_bar;
            CREATE TABLE market.corporate_action (
                symbol VARCHAR, ex_date DATE, action_type VARCHAR, bonus_share_ratio DECIMAL,
                transfer_share_ratio DECIMAL, rights_issue_ratio DECIMAL, split_ratio DECIMAL
            );
        """)
        yield con


def snapshot(con):
    store = Mock(latest_release_tag="warm-v1")
    store.connect.return_value = nullcontext(con)
    result = inspect_close(" 600036.sh ", DAY, store=store)
    store.connect.assert_called_once_with(read_only=True)
    return result


def test_snapshot_checks_prices_and_ignores_other_dates_and_symbols(market):
    first = snapshot(market)
    assert first["symbol"] == "600036.SH" and first["sessions"] == LOOKBACK
    assert first["start_date"] == DAY-timedelta(days=LOOKBACK-1)
    assert first["research_only"] and not first["pit_verified"]
    assert len(first["features"]) == 8
    assert first["features"]["close_location"] == Decimal("0.5")
    assert first["adjustment_release"] == "adjusted-v1"
    assert first["curated_release"] == "curated-v1"
    market.execute("""
        UPDATE market.daily_bar SET volume=999 WHERE trade_date > ?;
    """, [DAY])
    market.execute("""
        INSERT INTO market.daily_bar SELECT * REPLACE ('600000.SH' AS symbol)
        FROM market.daily_bar;
        INSERT INTO market.corporate_action VALUES
        ('600036.SH', '2026-12-22', 'bonus_share', 1, 0, 0, 0)
    """)
    assert snapshot(market) == first
    market.execute("UPDATE market.daily_bar SET source_name='revised' WHERE trade_date=?", [DAY])
    assert snapshot(market)["inputs_sha256"] != first["inputs_sha256"]


@pytest.mark.parametrize("mutation", [
    "UPDATE market.daily_bar SET is_suspended=true",
    "UPDATE market.daily_bar SET is_suspect=true",
    "UPDATE market.daily_bar SET quality_status='unverified'",
    "UPDATE market.daily_bar SET selected_raw_id=NULL",
    "UPDATE market.daily_bar SET selected_raw_id=-1",
    "UPDATE market.daily_bar SET source_name=' '",
    "UPDATE market.prices_qfq SET high=13",
    "UPDATE market.prices_qfq SET volume=99",
    "UPDATE market.prices_qfq SET qfq_factor=0.4",
    "UPDATE market.adjustment_factor SET source_name='other'",
    "UPDATE market.adjustment_factor SET quality_status='suspect'",
    "UPDATE market.adjustment_factor SET release_id=NULL",
    "UPDATE market.adjustment_factor SET release_id=' '",
    "UPDATE market.adjustment_factor SET release_id='superseded'",
    "UPDATE market.trading_calendar SET is_open=false",
    "INSERT INTO market.prices_qfq SELECT * FROM market.prices_qfq",
])
def test_invalid_inputs_refuse_snapshot(market, mutation):
    market.execute(mutation+" WHERE trade_date=?", [DAY])
    with pytest.raises(ValueError):
        snapshot(market)


def test_cash_dividend_and_share_unit_changes_are_distinct(market):
    market.execute("""
        INSERT INTO market.corporate_action VALUES
        ('600036.SH', '2026-12-20', 'cash_dividend', 0, 0, 0, NULL)
    """)
    assert snapshot(market)["trade_date"] == DAY
    market.execute("UPDATE market.corporate_action SET transfer_share_ratio=1")
    with pytest.raises(ValueError, match="公司行动"):
        snapshot(market)


def test_rebased_history_is_not_treated_as_current_unmodified_prices(market):
    market.execute("""
        UPDATE market.prices_qfq SET qfq_factor=0.4, high=8.8, low=7.2, close=8.0
        WHERE trade_date = ?
    """, [DAY])
    with pytest.raises(ValueError, match="跨版重标"):
        snapshot(market)


@pytest.mark.parametrize("change", [
    "is_active=false", "quality_status='pending'", "max_date='2026-12-20'",
])
def test_requires_current_trusted_release_covering_entire_window(market, change):
    market.execute(f"UPDATE lake.release SET {change} WHERE dataset='curated.prices_qfq'")
    with pytest.raises(ValueError, match="可信前复权"):
        snapshot(market)


def test_unrelated_active_releases_fail_closed(market):
    market.execute("UPDATE lake.release SET parent_release_id='stale'")
    with pytest.raises(ValueError, match="发布血缘"):
        snapshot(market)


def test_release_change_during_query_fails_closed(market, monkeypatch):
    before = price_volume_window.releases(market)
    monkeypatch.setattr(price_volume_window, "releases", Mock(side_effect=[before, []]))
    with pytest.raises(ValueError, match="版本已变化"):
        snapshot(market)


def test_invalid_security_rejected_before_read():
    store = Mock()
    with pytest.raises(ValueError, match="A 股"):
        inspect_close("510300.SH", DAY, store=store)
    store.connect.assert_not_called()


def test_cli_preserves_exact_values(monkeypatch, capsys, market):
    result = snapshot(market)
    reader = Mock(return_value=result)
    monkeypatch.setattr(cli, "inspect_close", reader)
    monkeypatch.setattr("sys.argv", ["inspect", "--symbol", "600036.SH", "--trade-date", str(DAY)])
    cli.main()
    reader.assert_called_once_with("600036.SH", DAY)
    assert json.loads(capsys.readouterr().out)["features"]["close_location"] == "0.5000000000"
