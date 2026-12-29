"""Purely synthetic index layers. The warm reader uses DuckDB's in-memory test macro."""

import json
from contextlib import nullcontext
from datetime import date
from decimal import Context, Decimal as D, Inexact, localcontext
from types import SimpleNamespace

import duckdb
import pytest

from scripts.research import index_distribution as distribution, index_range_strength as prices
from tests import test_index_range_strength as legacy

db = legacy.db
DAY, DAYS, INDEX = legacy.DAY, legacy.DAYS, legacy.INDEX
PARTS = ("raw_moments_20", "range_today", "range_mean_60", "siegel_20")


@pytest.fixture
def market(db, monkeypatch):
    db.execute("""
        CREATE OR REPLACE TABLE market.trading_calendar AS
        SELECT *, lag(trade_date) OVER w AS previous_trade_date,
               lead(trade_date) OVER w AS next_trade_date, false AS is_half_day
        FROM market.trading_calendar WINDOW w AS (PARTITION BY exchange ORDER BY trade_date);
        CREATE TABLE market.daily_bar AS SELECT * EXCLUDE(layer) FROM bars
    """)
    calls = []

    def execute(sql, *params):
        calls.append((" ".join(sql.split()), *params))
        return db.execute(sql, *params)

    def connect(path, **kwargs):
        calls.append(("CONNECT", path, kwargs))
        if path != ":memory:":
            assert kwargs["read_only"]
        return nullcontext(SimpleNamespace(execute=execute))

    def check(store, release, schema, table):
        assert release in (None, "new") and (schema, table) == ("market", "daily_bar")
        return "new"

    def layers(store, tag):
        assert tag == "new"
        return legacy.LAYERS

    monkeypatch.setattr(prices, "duckdb", SimpleNamespace(connect=connect, Error=duckdb.Error))
    monkeypatch.setattr(prices, "WarmLayerStore", object)
    monkeypatch.setattr(prices, "checked_release", check)
    monkeypatch.setattr(prices, "daily_bar_layers", layers)
    return db, calls


def _row(*, main=False):
    report = distribution.read(DAY, [INDEX], main_market=main)
    assert report["research_only"] and report["diagnostic_only"]
    assert not report["execution_eligible"] and not report["pit_verified"]
    return report["results"][0]


def _constant(db, value="100"):
    db.execute("""
        UPDATE bars SET open=?::DECIMAL(18,4), high=?::DECIMAL(18,4),
                        low=?::DECIMAL(18,4), close=?::DECIMAL(18,4)
    """, [value]*4)


def test_noncentral_odd_moments_and_two_sided_ratios_of_different_opens(market):
    db, _ = market
    db.execute("UPDATE bars SET open=100, high=130, low=90, close=100")
    db.execute("UPDATE bars SET open=200, high=240, low=50, close=50 WHERE trade_date=?", [DAY])
    with localcontext(prec=4) as ctx:
        ctx.traps[Inexact] = True
        row = _row()
        assert ctx.traps[Inexact]
    assert row["status"] == "ok" and row["consecutive_prices"] == 60
    moments = row["raw_moments_20"]
    assert moments["window_start"] == DAYS[-21] and moments["required_sessions"] == 21
    assert moments["values"] == {str(k): str(D("-0.5")**k / 20) for k in range(2, 8)}
    assert row["range_today"]["values"] == dict(up="0.2", down="0.75", spread="-0.55")
    mean = row["range_mean_60"]["values"]
    with localcontext(Context(prec=48)):
        assert D(mean["up"]) == D(179) / 600 and D(mean["down"]) == D(133) / 1200
    assert D(mean["spread"]) == D("0.1875")
    assert row["siegel_20"]["values"]["endpoint_points"] == "100"


def test_repeated_median_uses_two_middle_local_slopes_and_fits_the_endpoint(market):
    db, _ = market
    _constant(db)
    db.execute("UPDATE bars SET high=110, close=110 WHERE trade_date>=?", [DAYS[-10]])
    # For ten 100s followed by ten 110s, each point has nine zero slopes.
    # Its tenth slope is 10 / distance to the farthest opposite observation.
    # The middle pair across the 20 pointwise medians is 10/15 and 10/14.
    fit = _row()["siegel_20"]
    assert fit["window_start"] == DAYS[-20]
    with localcontext(Context(prec=48)):
        assert D(fit["values"]["slope_points_per_session"]) == D(29)/42
        assert D(fit["values"]["intercept_points"]) == D(8269)/84
        assert D(fit["values"]["endpoint_points"]) == D(9371)/84


def test_quadratic_closes_and_sparse_extremes_are_fitted_in_index_points(market):
    db, _ = market
    db.execute("""
        UPDATE bars SET open=100, low=100, high=500, close=100+(selected_raw_id-599)**2
        WHERE selected_raw_id>=599
    """)
    fit = _row()["siegel_20"]["values"]
    assert fit == dict(slope_points_per_session="19", intercept_points="35", endpoint_points="396")
    db.execute("""
        UPDATE bars SET open=50, low=1, high=50000, close=100-(selected_raw_id-599)*0.0025
        WHERE selected_raw_id>=599;
        UPDATE bars SET close=30000 WHERE selected_raw_id IN (599,604,618)
    """)
    fit = _row()["siegel_20"]["values"]
    assert fit == dict(
        slope_points_per_session="-0.0025", intercept_points="100", endpoint_points="99.9525",
    )


def test_zero_return_flat_ranges_and_constant_line_are_valid(market):
    db, _ = market
    _constant(db)
    row = _row()
    assert row["status"] == "ok" and row["gaps"] == {}
    assert set(row["raw_moments_20"]["values"].values()) == {"0"}
    assert row["range_mean_60"]["values"] == row["range_today"]["values"] == {
        "up": "0", "down": "0", "spread": "0",
    }
    assert row["siegel_20"]["values"] == dict(
        slope_points_per_session="0", intercept_points="100", endpoint_points="100",
    )


@pytest.mark.parametrize("before", ["99999999999999.9998", "0.0001"])
def test_seventh_moment_preserves_tiny_or_extreme_nonzero_results(market, before):
    db, _ = market
    _constant(db, before)
    db.execute("""
        UPDATE bars SET high=99999999999999.9999, close=99999999999999.9999 WHERE trade_date=?
    """, [DAY])
    with localcontext(Context(prec=110)):
        change = (D("99999999999999.9999")-D(before)) / D(before)
        expected = change**7 / 20
        actual = D(_row()["raw_moments_20"]["values"]["7"])
        assert actual.is_finite() and actual > 0
        assert abs(actual / expected - 1) < D("1e-46")


@pytest.mark.parametrize("position,usable", [
    (-60, {"raw_moments_20", "range_today", "siegel_20"}),
    (-21, {"range_today", "siegel_20"}), (-20, {"range_today"}), (-1, set()),
])
def test_gap_blocks_only_components_requiring_that_day(market, position, usable):
    db, _ = market
    missing = DAYS[position]
    db.execute("DELETE FROM bars WHERE trade_date=?", [missing])
    row = _row()
    assert row["status"] == ("partial" if usable else "blocked")
    assert row["gaps"] == {"missing_bar": [missing]}
    assert row["consecutive_prices"] == -position-1
    for name in PARTS:
        item = row[name]
        assert (item["values"] is not None) == (name in usable)
        assert item["blocking_dates"] == ([] if name in usable else [missing])
        assert item["consecutive_shortfall"] == max(0, item["required_sessions"]+position+1)
        assert item["calendar_shortfall"] == 0


def test_short_calendar_does_not_invent_missing_dates_or_returns(market):
    db, _ = market
    db.execute("DELETE FROM market.trading_calendar WHERE trade_date<?", [DAYS[-20]])
    row = _row()
    assert row["calendar_sessions_missing"] == 40 and not row["gaps"]
    assert row["raw_moments_20"]["calendar_shortfall"] == 1
    assert row["raw_moments_20"]["values"] is None and row["siegel_20"]["values"]


@pytest.mark.parametrize("main", [True, False])
def test_both_venues_and_bars_missing_same_date_cannot_bridge_stale_links(market, main):
    db, _ = market
    db.execute("""
        DELETE FROM market.trading_calendar WHERE trade_date='2025-12-30';
        DELETE FROM market.daily_bar WHERE trade_date='2025-12-30';
        DELETE FROM bars WHERE trade_date='2025-12-30'
    """)
    row = _row(main=main)
    assert row["status"] == "blocked" and row["consecutive_prices"] == 0
    assert row["gaps"] == {"calendar_conflict": [DAYS[-3], DAY]}
    assert row["range_today"]["blocking_dates"] == [DAY]
    assert all(row[key]["values"] is None for key in PARTS)


@pytest.mark.parametrize("position,edit", [
    (-1, "previous_trade_date='2025-12-29'"),
    (-3, "previous_trade_date='2025-12-28'"),  # Monday linked to Sunday
    (-1, "next_trade_date=trade_date"),
    (-60, "previous_trade_date=trade_date+1"),
    (-24, "next_trade_date=trade_date+7"),
])
def test_link_conflicts_are_local_to_venue_and_dependent_windows(market, position, edit):
    db, _ = market
    db.execute("""
        INSERT INTO market.security SELECT * REPLACE ('000001.SH' AS symbol) FROM market.security;
        INSERT INTO bars SELECT * REPLACE ('000001.SH' AS symbol,
                                           selected_raw_id+1000 AS selected_raw_id) FROM bars
    """)
    sh, csi = distribution.read(DAY, [INDEX, "000001.SH"])["results"]
    day = DAYS[position]
    db.execute(f"UPDATE market.trading_calendar SET {edit} WHERE exchange='SZ' AND trade_date=?",
               [day])
    clean, row = distribution.read(DAY, [INDEX, "000001.SH"])["results"]
    assert clean == sh and clean["status"] == "ok"
    assert row["gaps"] == {"calendar_conflict": [day]}
    assert row["inputs_sha256"] != csi["inputs_sha256"]
    assert row["calendar_sha256"] != csi["calendar_sha256"]
    for key in PARTS:
        available = row[key]["required_sessions"] < -position
        assert (row[key]["values"] is not None) == available
        assert row[key]["blocking_dates"] == ([] if available else [day])


def test_weekend_cannot_be_an_open_session_even_without_explicit_links(market):
    db, _ = market
    db.execute("""
        UPDATE market.trading_calendar SET previous_trade_date=NULL, next_trade_date=NULL;
        UPDATE market.trading_calendar SET trade_date='2025-12-28' WHERE trade_date='2025-12-29';
        UPDATE bars SET trade_date='2025-12-28' WHERE trade_date='2025-12-29'
    """)
    row = _row()
    assert row["gaps"] == {"calendar_conflict": [date(2025, 12, 28)]}
    assert row["consecutive_prices"] == 2 and row["range_today"]["values"]


def test_declared_holiday_gap_and_half_day_are_valid_without_reading_future_calendar(market):
    db, _ = market
    db.execute("""
        DELETE FROM market.trading_calendar WHERE trade_date='2025-12-30';
        DELETE FROM bars WHERE trade_date='2025-12-30';
        UPDATE market.trading_calendar SET next_trade_date='2025-12-31'
        WHERE trade_date='2025-12-29';
        UPDATE market.trading_calendar SET previous_trade_date='2025-12-29', is_half_day=true,
            next_trade_date='2026-01-05' WHERE trade_date='2025-12-31'
    """)
    before = _row()
    assert before["status"] == "ok" and not before["gaps"]
    db.execute("""
        INSERT INTO market.trading_calendar SELECT * REPLACE ('2026-01-02'::DATE AS trade_date)
        FROM market.trading_calendar WHERE trade_date='2025-12-31'
    """)
    assert _row() == before
    db.execute("UPDATE market.trading_calendar SET previous_trade_date=NULL WHERE trade_date=?",
               [DAY])
    after = _row()
    assert after["status"] == "ok" and before["inputs_sha256"] != after["inputs_sha256"]


@pytest.mark.parametrize("edit,issue", [
    ("UPDATE bars SET quality_status='suspect' WHERE trade_date=?", "untrusted_index_bar"),
    ("UPDATE bars SET security_type='etf' WHERE trade_date=?", "untrusted_index_bar"),
    ("UPDATE bars SET is_suspended=true WHERE trade_date=?", "suspended"),
    ("UPDATE bars SET source_name='  ' WHERE trade_date=?", "untraceable_bar"),
    ("UPDATE bars SET open=0 WHERE trade_date=?", "invalid_price"),
    ("INSERT INTO bars SELECT * FROM bars WHERE trade_date=?", "duplicate_bar"),
    ("DELETE FROM market.trading_calendar WHERE exchange='SZ' AND trade_date=?",
     "calendar_conflict"),
    ("INSERT INTO market.security_status_event VALUES ('000300.SH',?,'suspended','s',NULL,NULL)",
     "suspended"),
])
def test_shared_price_and_session_validation(market, edit, issue):
    db, _ = market
    db.execute(edit, [DAY])
    row = _row()
    assert row["status"] == "blocked" and row["gaps"] == {issue: [DAY]}
    assert all(row[key]["values"] is None for key in PARTS)


def test_future_rows_and_observations_before_sixty_sessions_do_not_change_evidence(market):
    db, _ = market
    before = _row()
    db.execute("""
        INSERT INTO bars SELECT * REPLACE (trade_date+1 AS trade_date) FROM bars
        WHERE selected_raw_id=618;
        UPDATE bars SET is_suspect=true, selected_raw_id=618 WHERE selected_raw_id<=558
    """)
    assert before == _row()
    db.execute("UPDATE bars SET source_name='other' WHERE trade_date=?", [DAY])
    after = _row()
    assert before["inputs_sha256"] != after["inputs_sha256"]
    assert after["accepted_sources"] == {"feed": 59, "other": 1}


def test_scope_read_only_transactions_and_no_cross_origin_fallback(market, capsys):
    db, calls = market
    args = ["--as-of", str(DAY)]
    assert distribution.main([*args, "--main-market"]) == 0
    main = json.loads(capsys.readouterr().out)
    assert calls[0][0] == "CONNECT" and calls[0][2]["read_only"]
    assert calls[1][0] == "BEGIN TRANSACTION" and calls[-1][0] == "COMMIT"
    assert sum("market.daily_bar" in call[0] for call in calls) == 1
    assert not any("read_parquet" in call[0] for call in calls)
    assert main["origin"] == "main_market" and main["release"] is None and not main["layers"]
    assert main["required_sessions"] == 60 and main["results"][0]["start"] == str(DAYS[-60])
    assert main["moment_orders"] == list(range(2, 8)) and main["endpoint_ordinal"] == 19
    assert not main["centered"] and not main["annualized"]
    calendars = [call[1][-1] for call in calls if "trading_calendar" in call[0]]
    assert calendars == [60, 60, DAYS[-60:]]
    calls.clear()
    assert distribution.main([*args, "--release-tag", "new"]) == 0
    warm = json.loads(capsys.readouterr().out)
    assert warm["origin"] == "warm_release" and warm["layers"] == ["new", "base"]
    assert warm["release"] == "new" and warm["version"] == distribution.VERSION
    assert warm["results"][0]["inputs_sha256"] != main["results"][0]["inputs_sha256"]
    assert not any("market.daily_bar" in call[0] for call in calls)
    assert any("read_parquet" in call[0] for call in calls)
    db.execute("DELETE FROM bars WHERE trade_date=?", [DAY])
    assert _row()["status"] == "blocked" and _row(main=True)["status"] == "ok"
    db.execute("DELETE FROM market.daily_bar WHERE trade_date=?", [DAYS[-2]])
    assert _row(main=True)["consecutive_prices"] == 1


def test_invalid_identity_future_session_and_incompatible_arguments(market):
    db, calls = market
    with pytest.raises(prices.InputIssue, match="session_not_settled"):
        distribution.read(date.max, [INDEX])
    for symbol in ("H00300.SH", "510300.SH", "600519.SH"):
        with pytest.raises(prices.InputIssue, match="distinct_broad_price_indices"):
            distribution.read(DAY, [symbol])
    with pytest.raises(SystemExit):
        distribution.main(["--as-of", str(DAY), "--release-tag", "new", "--main-market"])
    assert not calls
    db.execute("UPDATE market.security SET security_type='stock'")
    assert _row()["reason"] == "unconfirmed_index_identity"


def test_baseline_regression_outputs_and_digests_are_unchanged_by_shared_validation(market):
    # Recorded from the original v1 implementation and this deterministic in-memory fixture.
    expected = {
        True: "fecf8baa276fef55a637dc5b1f2b7a503d4940ad061740e6dd4017450e1c2050",
        False: "be72eb144cb825ae181929c927fb82ba12e512b7744a1be7ef79e979c9d494fe",
    }
    for main, digest in expected.items():
        report = prices.read(DAY, [INDEX], main_market=main)
        assert prices._digest(report) == digest
    market[0].execute("DELETE FROM bars WHERE selected_raw_id<=378")
    short = prices.read(DAY, [INDEX])
    short_digest = "5dd421685443ce559ce4566222908020d4e9f86c315298e51f1fed4e16f91c6b"
    assert prices._digest(short) == short_digest
