"""Exact cross-sectional comparisons and fixed membership on synthetic calendars."""

import json
from contextlib import nullcontext
from dataclasses import replace
from decimal import ROUND_DOWN, ROUND_UP, Decimal as D, localcontext
from fractions import Fraction as F
from types import SimpleNamespace

import pytest

from scripts.research import stock_peer_volatility as volatility
from scripts.research.stock_peer_window import candles, market
from tests import test_stock_session_returns as source

db = source.db
A, B, DAYS, END = source.A, source.B, source.DAYS, source.END


def report(db, names=(A, B)):
    ref = market.reference(db, END, list(names), history=21)
    candles.check_full_days(db, ref)
    return volatility.snapshot(db, ref, source.LAYERS, "delta")


@pytest.mark.parametrize(("values", "expected"), [
    ((0, 0, 0), [0, 0, 0]), ((0, 1, 1), [-1, 1, 1]),
    ((2, 8, 18), [-1, 0, 1]), ((1, 2, 3), [-1, 1, 1]),
    ((0, 4, 16), [-1, 0, 1]),
    ((1, (1+F(1, 10**60))**2), [-1, 1]),
])
def test_sign_of_deviation_not_variance_and_exact_ties(values, expected):
    sample = list(map(F, values))
    with localcontext() as ctx:
        ctx.prec = 3
        assert [volatility._relative_sign(v, sample) for v in sample] == expected


def test_uncertain_order_is_not_a_tie_or_an_arbitrary_rank():
    sample = [F(1), F(2)]
    # Construct two irrational roots bracketing an unresolved comparison.
    sample.append(F(6) - 4*F("1.41421356237309504880168872420969807856967187537694807317668"))
    assert volatility._relative_sign(sample[0], sample) is None


def test_signed_returns_report_sample_std_and_raw_mean_independently():
    xs = [F(1, 100), F(3, 100)] * 10
    columns = {"a": xs, "b": [x*2 for x in xs], "c": [-x*3 for x in xs]}
    with localcontext() as ctx:
        ctx.prec = 4
        result = volatility._analyze(DAYS[-20:], columns)
    assert result["status"] == "ok"
    a, b, c = result["results"]
    assert [a["relative_sign"], b["relative_sign"], c["relative_sign"]] == [-1, 0, 1]
    assert b["sample_std"] == result["mean_sample_std"]
    assert abs(D(a["sample_std"])**2 - D(1)/9500) < D("1e-26")
    assert [r["mean_return"] for r in (a, b, c)] == ["0.02", "0.04", "-0.06"]
    assert [r["signed_mean"] for r in (a, b, c)] == ["-0.02", "0", "-0.06"]


def test_one_settled_snapshot_is_invariant_to_future_bars_and_input_order(db):
    original = report(db)
    assert original["status"] == "ok" and original["research_only"]
    assert original["start"] == DAYS[-21] and original["first_target"] == DAYS[-20]
    assert not original["pit_verified"] and not original["execution_eligible"]
    assert original["layers"] == ["delta", "base"]
    assert set(original["panels"]) == {"overnight", "daytime", "close_return"}
    assert all(len(p["results"]) == 2 for p in original["panels"].values())
    db.execute("UPDATE bars SET open=92 WHERE trade_date>? OR trade_date<?", [END, DAYS[-21]])
    assert report(db, (B, A)) == original
    db.execute("UPDATE bars SET selected_raw_id=NULL WHERE symbol=? AND trade_date=?", [A, END])
    updated = report(db)
    assert updated["inputs_sha256"] != original["inputs_sha256"]
    assert updated["inputs"][0]["missing_raw_id_dates"] == [END]
    assert updated["panels"] == original["panels"]


def test_ambiguous_ex_date_retains_daytime_only(db):
    db.execute("""INSERT INTO market.corporate_action (symbol, ex_date, action_type, source_name)
                  VALUES (?, ?, 'split', 's')""", [A, DAYS[-6]])
    result = report(db)
    assert result["status"] == "partial"
    assert result["inputs"][0]["gaps"] == {"ambiguous_distribution": [DAYS[-6]]}
    assert result["panels"]["daytime"]["status"] == "ok"
    for key in ("overnight", "close_return"):
        panel = result["panels"][key]
        assert panel["status"] == "blocked" and panel["results"] == []
        assert panel["missing_dates"] == {A: [DAYS[-6]], B: []}


def test_rejected_revision_blocks_each_affected_panel_and_next_bridge(db):
    db.execute("""INSERT INTO bars SELECT * REPLACE ('delta' AS layer, true AS is_suspect)
                  FROM bars WHERE symbol=? AND trade_date=?""", [A, DAYS[-2]])
    result = report(db)
    assert result["status"] == "blocked"
    assert result["inputs"][0]["gaps"] == {"untrusted_bar": [DAYS[-2]]}
    for key, panel in result["panels"].items():
        assert panel["blocker"] == "incomplete_panel" and not panel["results"]
        assert panel["missing_dates"][B] == []
        assert panel["missing_dates"][A] == (DAYS[-2:-1] if key == "daytime" else DAYS[-2:])


def test_exactly_twenty_days_suffice_for_daytime_but_no_synthetic_first_overnight(db):
    db.execute("DELETE FROM market.trading_calendar WHERE trade_date<?", [DAYS[-20]])
    result = report(db)
    assert result["calendar_shortfall"] == 1 and result["status"] == "partial"
    assert result["panels"]["daytime"]["status"] == "ok"
    assert result["panels"]["overnight"]["missing_dates"][B] == [DAYS[-20]]
    db.execute("DELETE FROM market.trading_calendar WHERE trade_date<?", [END])
    result = report(db)
    assert result["status"] == "blocked"
    assert result["panels"]["daytime"]["target_shortfall"] == 19


@pytest.mark.parametrize("symbols", [[A], [A, A], [A, B]*11, [A, "510300.SH"], [B, A]])
def test_snapshot_does_not_shrink_or_reorder_the_declared_group(db, symbols):
    ref = market.reference(db, END, [A, B], history=21)
    with pytest.raises(ValueError):
        volatility.snapshot(db, replace(ref, symbols=symbols), source.LAYERS, "delta")


def test_snapshot_guards_calendar_bounds_and_external_rounding(db):
    ref = market.reference(db, END, [A, B], history=22)
    for days in (ref.days, [], [END, END]):
        with pytest.raises(ValueError, match="invalid_calendar"):
            volatility.snapshot(db, replace(ref, days=days), source.LAYERS, "delta")
    with localcontext() as ctx:
        ctx.rounding = ROUND_UP
        baseline = report(db)
        ctx.rounding = ROUND_DOWN
        assert report(db) == baseline


@pytest.mark.parametrize("bad", ["amount=1", "close=100.0001", "volume=100.5"])
def test_inconsistent_trades_do_not_contribute_returns(db, bad):
    db.execute(f"UPDATE bars SET {bad} WHERE trade_date=? AND symbol=?", [DAYS[-2], A])
    result = report(db)
    assert result["status"] == "blocked"
    assert result["inputs"][0]["gaps"] == {"inconsistent_prints": [DAYS[-2]]}
    assert result["panels"]["close_return"]["missing_dates"][A] == DAYS[-2:]


def test_aggregate_digest_records_rejection_even_if_textual_values_match(db):
    original = report(db)
    db.execute("ALTER TABLE bars ALTER COLUMN volume TYPE VARCHAR")
    bad = report(db)
    assert bad["status"] == "blocked"
    assert bad["inputs_sha256"] != original["inputs_sha256"]


def test_read_only_cli(db, monkeypatch, capsys):
    calls = []

    def connect(path, **kwargs):
        calls.append((path, kwargs))
        return nullcontext(db)

    monkeypatch.setattr(candles, "duckdb", SimpleNamespace(connect=connect))
    monkeypatch.setattr(candles, "WarmLayerStore", object)
    monkeypatch.setattr(candles, "checked_release", lambda store, tag, *args: tag)
    monkeypatch.setattr(candles, "daily_bar_layers", lambda *args: source.LAYERS)
    head = ["--as-of", str(END), "--release-tag", "delta", "--symbol", A]
    for args in ([], ["--symbol", A], ["--symbol", "510300.SH"], ["--symbol", B]*20):
        assert volatility.main(head+args) == 1
        assert json.loads(capsys.readouterr().out)["status"] == "blocked"
    assert not calls
    assert volatility.main(head+["--symbol", B]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "ok" and data["release"] == "delta"
    assert len(calls) == 2 and calls[0][1]["read_only"] and calls[1][0] == ":memory:"
    db.execute("UPDATE market.trading_calendar SET is_half_day=true WHERE trade_date=?", [END])
    assert volatility.main(head+["--symbol", B]) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "inconsistent_full_day_calendar"
