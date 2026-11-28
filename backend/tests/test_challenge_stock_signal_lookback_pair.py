from datetime import date, datetime, timedelta
from decimal import Decimal as D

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
