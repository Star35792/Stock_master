from dataclasses import replace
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
    monkeypatch.setattr(pair, "freeze_pair", lambda *args, **kwargs: frozen)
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
    monkeypatch.setattr(pair, "freeze_pair", lambda *args, **kwargs: frozen)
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
    monkeypatch.setattr(pair, "freeze_pair", lambda *args, **kwargs: frozen)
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
    assert result["groups"][20]["touch_path"]["first_touch_counts"] == {
        "intraday_below": 1, "unknown": 3,
    }


@pytest.mark.parametrize(("opening", "low", "relation"), [
    ("9.4", "9.2", "open_below"), ("9.5", "9.2", "open_at"),
    ("10", "9.2", "intraday_below"), ("10", "9.5", "intraday_at"),
])
def test_first_touch_separates_opening_and_intraday_evidence(opening, low, relation):
    days = tuple(date(2026, 9, d) for d in (24, 28, 29, 30)) + (date(2026, 10, 8),)
    prices = dict.fromkeys(days, (D(10), D(10), D("10.1")))
    prices[days[0]] = (D(opening), D(low), D(10))
    prices[days[1]] = (D("9.31"), D(9), D("9.4"))
    path = pair._touch_path(days, prices, set(), D("9.5"), set())
    assert path["relation"] == relation and path["first_touch_session"] == 1
    assert path["next_open"] == {
        "date": days[1], "missing_reason": None, "price": D("9.31"),
        "relative_to_limit": D("-.02"),
    }
    assert path["fifth_close"]["date"] == days[-1]


def test_first_touch_does_not_skip_unknown_days_or_erase_a_verified_touch():
    prices = dict.fromkeys(FORWARD, (D(10), D(10), D(10)))
    prices[FORWARD[1]] = (D(10), D(9), D(10))
    first, hit, next_day, *_ = FORWARD
    early_gap = pair._touch_path(FORWARD, prices, set(), D("9.5"), {first})
    assert early_gap == {
        "status": "unknown", "blocked_day": first, "missing_reason": "unverified_postclose_price",
    }
    late_action = pair._touch_path(FORWARD, prices, {FORWARD[-1]}, D("9.5"), set())
    assert late_action["first_touch"] == hit
    assert late_action["next_open"]["date"] == next_day
    assert late_action["fifth_close"]["missing_reason"] == "corporate_action"
    assert late_action["fifth_close"]["relative_to_limit"] is None

    del prices[next_day]
    missing_next = pair._touch_path(FORWARD, prices, set(), D("9.5"), set())
    assert missing_next["first_touch"] == hit
    assert missing_next["next_open"]["missing_reason"] == "missing_price"
    assert missing_next["fifth_close"]["missing_reason"] == "missing_price"


def test_one_lot_budget_preserves_seats_and_resolves_only_over_budget_unknowns():
    shared_unknown = ("600001.SH", D("9.50"))
    same_symbol = "000002.SZ"
    expensive = (same_symbol, D("49.95"))
    affordable = (same_symbol, D("49.94"))
    exclusive_unknown = ("600003.SH", D("20.00"))
    no_hit = ("600004.SH", D("20.00"))
    unknown_expensive = ("600005.SH", D("50.00"))
    known_hit = ("600006.SH", D("20.00"))
    keys = {
        20: (shared_unknown, expensive, no_hit, unknown_expensive),
        10: (shared_unknown, affordable, exclusive_unknown, known_hit),
    }
    states = dict.fromkeys((shared_unknown, exclusive_unknown, unknown_expensive))
    states.update({expensive: True, affordable: True, known_hit: True, no_hit: False})
    labels = {
        key: {h: {"price_touched": touched} for h in pair.TOUCH_HORIZONS}
        for key, touched in states.items()
    }

    preopen = pair.one_lot_budget_report(keys, EXECUTION)
    evaluated = pair.one_lot_budget_report(keys, EXECUTION, labels=labels)

    assert preopen["groups"][20]["candidates"][1] == {
        "symbol": same_symbol, "technical_limit": D("49.95"), "reserve": D("5000.293207"),
        "within_budget": False,
    }
    assert preopen["groups"][10]["candidates"][1]["reserve"] == D("4999.293148")
    assert preopen["groups"][20]["within_budget"] == 2
    assert preopen["groups"][10]["within_budget"] == 4
    for n in keys:
        assert evaluated["groups"][n]["candidates"] == preopen["groups"][n]["candidates"]
        assert "touch" not in preopen["groups"][n]
    for horizon in pair.TOUCH_HORIZONS:
        assert evaluated["groups"][20]["touch"][horizon] == {"known": 3, "hit": 0}
        assert evaluated["groups"][10]["touch"][horizon] == {"known": 2, "hit": 2}
        assert evaluated["challenger_minus_baseline"][horizon] == {
            "lower": D("0.5"), "upper": D("0.75"),
        }


def test_affordable_selection_keeps_full_pool_ranks_and_exact_fee_boundary():
    prices = ("0.00", "49.95", "49.94", "8.50", "50.00", "9.00", "9.25", "9.50")
    ranked = [replace(signal, technical_limit=D(price))
              for signal, price in zip(_signals(*"ABCDEFGH"), prices, strict=True)]
    result = pair._affordable_seats(ranked, EXECUTION)
    assert [(rank, s.symbol, s.technical_limit) for rank, s in result] == [
        (3, "C", D("49.94")), (4, "D", D("8.50")), (6, "F", D("9.00")), (7, "G", D("9.25")),
    ]


@pytest.mark.parametrize("enough_seats", (True, False))
def test_historical_affordable_comparison_retains_seats(monkeypatch, enough_seats):
    long = _signals("A", "B", "C", "D")
    short = _signals("B", "E", "F", "G")
    replacement = _signals("B", "F", "G", "H") if enough_seats else _signals("B", "F", "G")
    replacement_ranks = (1, 3, 4, 5)[:len(replacement)]
    frozen = pair.WindowPair(
        (EXECUTION - timedelta(days=1),), 8, "fixture", {20: long, 10: short},
        affordable_candidates={20: tuple(enumerate(long, 1)),
                               10: tuple(zip(replacement_ranks, replacement, strict=True))},
    )

    def freeze(db, execution, cutoff, *, include_affordable_seats):
        assert include_affordable_seats
        assert execution == EXECUTION and cutoff < OBSERVED
        return frozen

    read_symbols = []

    def label_inputs(db, symbols, forward, observed_at, *, require_postclose_lineage):
        assert require_postclose_lineage
        read_symbols.append(set(symbols))
        return {s: dict.fromkeys(forward, (D(10), D(9), D(11))) for s in symbols}, {}, {}

    monkeypatch.setattr(pair, "freeze_pair", freeze)
    monkeypatch.setattr(pair, "_future_sessions", lambda *args: FORWARD)
    monkeypatch.setattr(pair, "_label_inputs", label_inputs)
    report = pair.compare_window(None, EXECUTION, OBSERVED, include_affordable_seats=True)

    assert [s["symbol"] for s in report["groups"][10]["candidates"]] == list("BEFG")
    alt = report["affordable_selection"]
    assert alt["planned_seats_per_group"] == 4
    assert read_symbols[0] == set("ABCDEFG")
    if enough_seats:
        assert alt["status"] == "historical_diagnostic"
        assert [s["original_rank"] for s in alt["ranked_seats"][10]] == [1, 3, 4, 5]
        assert alt["groups"][10]["touch"][3] == {"known": 4, "hit": 4}
        assert read_symbols[1:] == [set("ABCDFGH")]
    else:
        assert alt["status"] == "insufficient_affordable_seats"
        assert len(alt["ranked_seats"][10]) == 3
        assert "groups" not in alt and len(read_symbols) == 1
