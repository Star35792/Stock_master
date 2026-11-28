from datetime import date, datetime, timedelta
from decimal import Decimal as D

import duckdb
import pytest

from scripts.research import challenge_stock_signal_lookback_pair as pair
from scripts.research.freeze_stock_condition_candidates import SHANGHAI, Signals

EXECUTION = date(2026, 9, 24)
OBSERVED = datetime(2026, 11, 28, 12, tzinfo=SHANGHAI)
FORWARD = tuple(EXECUTION + timedelta(days=i) for i in range(5))


def _signals(*symbols: str) -> tuple[Signals, ...]:
    return tuple(Signals(s, D(10), D(0), D(0), D(60_000_000), D(10), D(9)) for s in symbols)


def test_pair_preserves_seats_and_bounds_unknown_exclusive_touch(monkeypatch) -> None:
    frozen = pair.WindowPair(
        (EXECUTION - timedelta(days=1),), 8, "fixture",
        {20: _signals("S", "A", "B", "C"), 10: _signals("S", "D", "E", "F")},
    )
    monkeypatch.setattr(pair, "freeze_pair", lambda *args: frozen)
    monkeypatch.setattr(pair, "_future_sessions", lambda *args: FORWARD)

    def label_prices(db, symbols, forward, observed_at):
        assert symbols == ("A", "B", "C", "D", "E", "F", "S")
        prices = {
            s: {day: (D(10), D(9) if s in ("A", "E") else D("9.5"), D(11)) for day in forward}
            for s in ("A", "B", "D", "E", "F")
        }
        prices["D"][forward[1]] = (D(10), D(9), D(11))
        return prices, {"S": {forward[0]}, "D": {forward[3]}}

    monkeypatch.setattr(pair, "_label_prices", label_prices)
    result = pair.compare_window(None, EXECUTION, OBSERVED)
    long, short = result["groups"][20], result["groups"][10]
    assert [c["symbol"] for c in short["candidates"]] == ["S", "D", "E", "F"]
    assert long["price"][5] == {"known": 2, "mean_open_to_close": None}
    assert short["price"][5] == {"known": 2, "mean_open_to_close": None}
    assert short["candidates"][0]["labels"][5]["missing_reason"] == "corporate_action"
    assert long["candidates"][3]["labels"][5]["missing_reason"] == "missing_price"
    assert short["candidates"][1]["labels"][5]["missing_reason"] == "corporate_action"
    assert short["touch"] == {1: {"known": 3, "hit": 1}, 3: {"known": 3, "hit": 2}}
    assert result["challenger_minus_baseline"] == {
        "price": {1: None, 5: None},
        "touch": {1: {"lower": D("-.25"), "upper": D(0)}, 3: {"lower": D(0), "upper": D(".25")}},
    }


def test_incomplete_pool_keeps_target_without_reading_any_outcomes(monkeypatch) -> None:
    frozen = pair.WindowPair((EXECUTION - timedelta(days=1),), 3, "fixture", {})
    monkeypatch.setattr(pair, "freeze_pair", lambda *args: frozen)
    monkeypatch.setattr(pair, "_future_sessions", lambda *args: FORWARD)

    def unexpected_outcomes(*args):
        pytest.fail("a pair without four common stocks must not query outcome prices")

    monkeypatch.setattr(pair, "_label_prices", unexpected_outcomes)
    result = pair.compare_window(None, EXECUTION, OBSERVED)
    assert result["status"] == "insufficient_shared_pool"
    assert result["reference_sessions"] == FORWARD
    assert result["groups"] == result["challenger_minus_baseline"] == {}


def test_complete_pair_reports_zero_price_difference_as_defined(monkeypatch) -> None:
    candidates = _signals("A", "B", "C", "D")
    frozen = pair.WindowPair(
        (EXECUTION - timedelta(days=1),), 4, "fixture",
        {20: candidates, 10: tuple(reversed(candidates))},
    )
    monkeypatch.setattr(pair, "freeze_pair", lambda *args: frozen)
    monkeypatch.setattr(pair, "_future_sessions", lambda *args: FORWARD)
    prices = {s: {day: (D(10), D(9), D(11)) for day in FORWARD} for s in ("A", "B", "C", "D")}
    monkeypatch.setattr(pair, "_label_prices", lambda *args: (prices, {}))

    report = pair.compare_window(None, EXECUTION, OBSERVED)
    assert report["groups"][20]["price"][5] == {"known": 4, "mean_open_to_close": D(".1")}
    assert report["challenger_minus_baseline"]["price"] == {1: D(0), 5: D(0)}


def test_forward_labels_require_the_selected_postclose_record_and_finished_batch() -> None:
    keys = {
        20: tuple((f"60000{i}.SH", D("9.50")) for i in (1, 2, 3, 5)),
        10: tuple((f"60000{i}.SH", D("9.50")) for i in (1, 4, 6, 7)),
    }
    with duckdb.connect(":memory:") as db:
        db.execute("""
            CREATE SCHEMA raw;
            CREATE SCHEMA market;
            CREATE TABLE raw.daily_bar AS
            SELECT n AS id, n AS batch_id, '60000' || n || '.SH' AS symbol,
                   DATE '2026-09-24' AS trade_date, 'stock' AS security_type,
                   'none' AS adjust_type, 'fixture' AS source_name,
                   10::DECIMAL(18,4) AS open, 11::DECIMAL(18,4) AS high,
                   9::DECIMAL(18,4) AS low, 11::DECIMAL(18,4) AS close,
                   100000::DECIMAL(24,4) AS volume, 1000000::DECIMAL(24,4) AS amount,
                   TIMESTAMPTZ '2026-09-24 15:30:00+08' AS imported_at
            FROM range(1,8) t(n);
            CREATE TABLE market.daily_bar AS
            SELECT * EXCLUDE (id,batch_id,imported_at), id AS selected_raw_id,
                   imported_at+INTERVAL 3 MINUTE AS created_at,
                   imported_at+INTERVAL 3 MINUTE AS updated_at,
                   'trusted' AS quality_status, false AS is_suspect, false AS is_suspended
            FROM raw.daily_bar;
            CREATE TABLE raw.import_batch AS
            SELECT id, source_name, 'partial' AS status,
                   imported_at-INTERVAL 2 HOUR AS started_at, imported_at AS finished_at
            FROM raw.daily_bar;
            CREATE TABLE market.corporate_action AS
            SELECT symbol, trade_date AS ex_date, created_at, updated_at
            FROM market.daily_bar WHERE selected_raw_id=5;
            UPDATE raw.daily_bar SET imported_at=imported_at-INTERVAL 1 HOUR WHERE id=2;
            UPDATE raw.daily_bar SET amount=amount+1 WHERE id=4;
            UPDATE raw.import_batch SET source_name='another' WHERE id=5;
            UPDATE market.daily_bar SET updated_at=updated_at-INTERVAL 1 HOUR
            WHERE selected_raw_id=6;
            DELETE FROM raw.daily_bar WHERE id=7;
        """)
        db.execute("UPDATE raw.import_batch SET finished_at=? WHERE id=3", [OBSERVED])

        historical = pair.evaluate_frozen_groups(db, keys, FORWARD, OBSERVED)
        result = pair.evaluate_frozen_groups(
            db, keys, FORWARD, OBSERVED, require_postclose_lineage=True,
        )

    assert historical["groups"][10]["price"][1]["known"] == 4
    assert result["label_evidence"] == {
        "policy": "selected_postclose_raw_v1",
        "checked_stock_days": 35,
        "verified_stock_days": 1,
        "unverified_stock_days": 6,
    }
    for group in result["groups"].values():
        assert group["selected"] == 4
        assert group["price"][1] == {"known": 1, "mean_open_to_close": None}
        assert group["touch"][1] == {"known": 1, "hit": 1}
    baseline = result["groups"][20]["candidates"]
    assert [seat["labels"][1]["missing_reason"] for seat in baseline] == [
        None, "unverified_postclose_price", "unverified_postclose_price", "corporate_action",
    ]
    assert result["challenger_minus_baseline"]["price"] == {1: None, 5: None}
