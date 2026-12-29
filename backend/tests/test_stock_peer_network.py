"""Exact cases for the two fixed-sample centralities, with no external market input."""

import json
from contextlib import nullcontext
from decimal import ROUND_DOWN, ROUND_UP, Decimal as D, localcontext
from fractions import Fraction as F
from types import SimpleNamespace

import pytest

from scripts.research import stock_peer_network as network
from scripts.research.stock_peer_window import candles, market
from tests import test_stock_session_returns as source

db = source.db
A, B, C = source.A, source.B, "600519.SH"
END, DATES = source.END, source.DAYS[-20:]


def wave(scale):
    return [F(scale * (-1)**i, 100) for i in range(20)]


def analyze(a, b, c):
    return network._analyze(DATES, {A: a, B: b, C: c})


def test_self_excluded_in_space_and_population_variance_in_time():
    panel = analyze(wave(1), wave(2), wave(-1))
    a, b, c = panel["results"]
    assert panel["status"] == "ok" and not panel["flat_cross_section_dates"]
    assert [r["scc"] for r in (a, b, c)] == ["0.5", "0.5", "0.25"]
    assert [r["tcc"] for r in (a, b, c)] == ["14", "0.875", "0.56"]
    assert sum(D(r["mean_squared_z"]) for r in (a, b, c)) == pytest.approx(D(3))


def test_constant_stock_blocks_complete_spatial_network_only():
    panel = analyze(wave(0), wave(2), wave(-1))
    assert panel["status"] == "partial" and panel["constant_symbols"] == [A]
    for r in panel["results"]:
        assert r["scc"] is r["mean_correlation_gap"] is None
        assert r["spatial_blocker"] == "constant_series" and r["tcc"] is not None


def test_perfect_correlation_and_zero_distance_from_sample_mean_are_undefined():
    panel = analyze(wave(1), wave(2), wave(3))
    a, b, c = panel["results"]
    assert all(r["spatial_blocker"] == "perfect_comovement" for r in (a, b, c))
    assert b["scc"] is b["tcc"] is None and b["temporal_blocker"] == "always_at_mean"
    assert D(b["mean_squared_z"]) == D(b["mean_correlation_gap"]) == 0
    assert D(a["tcc"]) == D(c["tcc"]) and D(a["tcc"]) > 0


def test_flat_dates_are_not_silently_skipped():
    a, b, c = wave(1), wave(2), wave(-1)
    b[3] = c[3] = a[3]
    panel = analyze(a, b, c)
    assert panel["status"] == "partial" and panel["flat_cross_section_dates"] == [DATES[3]]
    assert all(r["scc"] and r["temporal_blocker"] == "flat_cross_section"
               and r["tcc"] is None for r in panel["results"])
    flat = analyze(a, a, a)
    assert flat["status"] == "blocked" and flat["flat_cross_section_dates"] == DATES


def test_nearly_identical_series_do_not_collapse_at_display_precision():
    a, b, c = wave(1), wave(2), wave(3)
    b[-1] += F(1, 10**70)
    with localcontext() as ctx:
        ctx.prec = 4
        ctx.rounding = ROUND_DOWN
        result = analyze(a, b, c)
        ctx.rounding = ROUND_UP
        assert analyze(a, b, c) == result
    assert result["status"] == "ok"
    assert all(D(r["scc"]) > 10**134 for r in result["results"])
    assert D(result["results"][1]["tcc"]) > 10**134


def _third_stock(db):
    db.execute("""
        INSERT INTO market.security SELECT * REPLACE ('600519.SH' AS symbol)
            FROM market.security WHERE symbol='600000.SH';
        INSERT INTO bars SELECT * REPLACE ('600519.SH' AS symbol, selected_raw_id+1000
            AS selected_raw_id, (100+selected_raw_id%3)::DECIMAL(18,4) AS close)
            FROM bars WHERE symbol='600000.SH'
    """)


def report(db):
    ref = market.reference(db, END, [C, B, A], history=21)
    return network.snapshot(db, ref, source.LAYERS, "delta")


def test_ordered_evidence_and_incomplete_close_returns_block_both_dimensions(db):
    _third_stock(db)
    full = report(db)
    assert full["status"] == "ok" and full["window"] == 20
    assert full["research_only"] and not full["execution_eligible"]
    assert [r["symbol"] for r in full["inputs"]] == [A, B, C]
    db.execute("DELETE FROM bars WHERE trade_date>?", [END])
    assert report(db) == full
    db.execute("DELETE FROM bars WHERE symbol=? AND trade_date=?", [C, DATES[4]])
    partial = report(db)
    assert partial["inputs_sha256"] != full["inputs_sha256"]
    panel = partial["panels"]["close_return"]
    assert panel["status"] == "blocked" and panel["results"] == []
    assert panel["missing_dates"] == {A: [], B: [], C: DATES[4:6]}


def test_network_requires_three_stocks_and_preserves_read_only_layers(db, monkeypatch, capsys):
    calls = []

    def connect(path, **kwargs):
        calls.append((path, kwargs))
        return nullcontext(db)

    monkeypatch.setattr(candles, "duckdb", SimpleNamespace(connect=connect))
    monkeypatch.setattr(candles, "WarmLayerStore", object)
    monkeypatch.setattr(candles, "checked_release", lambda *args: "delta")
    monkeypatch.setattr(candles, "daily_bar_layers", lambda *args: source.LAYERS)
    head = ["--as-of", str(END), "--symbol", A, "--symbol", B]
    assert network.main(head) == 1 and not calls
    assert json.loads(capsys.readouterr().out)["reason"] == "too_few_peers"
    _third_stock(db)
    assert network.main(head+["--symbol", C]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "ok" and result["release"] == "delta"
    assert len(calls) == 2 and calls[0][1]["read_only"] and calls[1][0] == ":memory:"
