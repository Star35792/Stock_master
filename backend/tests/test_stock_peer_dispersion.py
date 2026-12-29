"""Synthetic, single-observation checks for the dispersion regression."""

import json
from contextlib import nullcontext
from decimal import ROUND_DOWN, ROUND_UP, Decimal as D, localcontext
from fractions import Fraction as F
from types import SimpleNamespace

import pytest

from scripts.research import stock_peer_dispersion as dispersion
from scripts.research.stock_peer_window import candles, market
from tests import test_stock_peer_network as network, test_stock_session_returns as source

db = source.db
A, B, C = network.A, network.B, network.C
DATES, END = source.DAYS[1:], source.END


def panel(means, spreads):
    # The absolute deviation of (m - 3d/2, m, m + 3d/2) is d.
    columns = {
        A: [m-3*d/2 for m, d in zip(means, spreads, strict=True)],
        B: means,
        C: [m+3*d/2 for m, d in zip(means, spreads, strict=True)],
    }
    return dispersion._analyze(DATES, columns)


def test_fit_uses_daily_pairs_and_abs_mean_with_equal_weight_and_zero_deviations():
    means = [F(i % 5, 100) * (-1)**i for i in range(60)]
    y = [F(1, 200) + abs(m)/2 - 2*m*m for m in means]
    result = panel(means, y)
    assert result["status"] == "ok"
    stats, = result["results"]
    assert stats["trade_date"] == END and stats["observations"] == 60
    assert D(stats["sample_mean_return"]) == D("-0.04") and D(stats["csad"]) == D("0.0218")
    assert D(stats["average_csad"]) == D("0.0138")
    fit = result["fit"]
    assert [D(fit[k]) for k in ("intercept", "linear", "quadratic")] == [D("0.005"), D(".5"), -2]
    assert fit["distinct_absolute_means"] == 5 and D(fit["r_squared"]) == 1
    assert 0 < D(fit["predictor_gap"]) < 1
    order = list(reversed(range(60)))
    assert panel([means[i] for i in order], [y[i] for i in order])["fit"] == fit


def test_orthogonal_noise_preserves_coefficients_but_reduces_fit_quality():
    xs = list(range(5))
    means = [F(i, 100) for i in xs]*12
    noise = [-1, 3, -3, 1, 0]
    y = [F(10+i*i+noise[i], 1000) for i in xs]*12
    fit = panel(means, y)["fit"]
    assert [D(fit[k]) for k in ("intercept", "linear", "quadratic")] == [D(".01"), 0, 10]
    expected = D(sum((i*i-6)**2 for i in xs))
    assert abs(D(fit["r_squared"]) - expected/(expected+20)) < D("1e-23")


@pytest.mark.parametrize("power", [-2000, 0, 2000])
@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_half_up_at_a_distant_rounding_boundary_without_double_rounding(power, delta):
    middle = 10**24+5
    n = (middle * 10**90 + delta) * 10**max(power, 0)
    d = 10**(90+max(-power, 0))
    expected = D(10**24 + (10 if delta >= 0 else 0)).scaleb(power)
    for sign in (1, -1):
        assert D(dispersion._ratio(sign*n, d)) == expected*sign


def test_raw_statistics_use_the_same_single_rounding_as_the_coefficients():
    x = F(10**24+5, 10**26) - F(1, 10**110)
    stats, = panel([x]*60, [x]*60)["results"]
    for key in ("sample_mean_return", "csad", "average_csad"):
        assert D(stats[key]) == D("0.01")


def test_exactly_distinct_but_close_predictors_are_not_rounded_into_a_tie():
    means = [F(1, 100)+F(i, 10**55) for i in range(60)]
    y = [F(1, 1000) + 3*m - 100*m*m for m in means]
    with localcontext() as ctx:
        ctx.prec, ctx.rounding = 4, ROUND_DOWN
        result = panel(means, y)
        ctx.rounding = ROUND_UP
        assert panel(means, y) == result
    fit = result["fit"]
    assert [D(fit[k]) for k in ("intercept", "linear", "quadratic")] == [D("0.001"), 3, -100]
    assert 0 < D(fit["predictor_gap"]) < D("1e-90")


@pytest.mark.parametrize(("means", "spreads", "reason"), [
    ([F(-1), F(1), F(0)]*20, [F(0), F(1)]*30, "singular_design"),
    ([F(0), F(1), F(2)]*20, [F(0)]*60, "constant_dispersion"),
    ([F(0), F(1), F(2)]*20, [F(1)]*60, "constant_dispersion"),
])
def test_degenerate_design_retains_the_measured_dispersion(means, spreads, reason):
    result = panel(means, spreads)
    assert result["status"] == "partial" and result["fit"]["blocker"] == reason
    assert D(result["results"][0]["csad"]) == spreads[-1]
    assert all(result["fit"][k] is None for k in ("intercept", "linear", "quadratic", "r_squared"))


def report(db):
    ref = market.reference(db, END, [C, B, A], history=61)
    return dispersion.snapshot(db, ref, source.LAYERS, "delta")


def test_entire_sixty_return_window_is_required_and_future_rows_ignored(db):
    network._third_stock(db)
    full = report(db)
    assert full["status"] == "ok" and full["first_target"] == DATES[0]
    assert full["panels"]["close_return"]["results"][0]["sample_size"] == 3
    assert full["research_only"] and not full["execution_eligible"]
    db.execute("DELETE FROM bars WHERE trade_date>?", [END])
    assert report(db) == full
    db.execute("DELETE FROM bars WHERE symbol=? AND trade_date=?", [C, source.DAYS[0]])
    blocked = report(db)
    assert blocked["status"] == "blocked" and blocked["inputs_sha256"] != full["inputs_sha256"]
    p = blocked["panels"]["close_return"]
    assert p["results"] == [] and "fit" not in p
    assert p["missing_dates"] == {A: [], B: [], C: [DATES[0]]}


def test_cli_does_not_treat_an_incomplete_cross_section_as_an_observation(db, monkeypatch, capsys):
    calls = []

    def connect(path, **kwargs):
        calls.append((path, kwargs))
        return nullcontext(db)

    monkeypatch.setattr(candles, "duckdb", SimpleNamespace(connect=connect))
    monkeypatch.setattr(candles, "WarmLayerStore", object)
    monkeypatch.setattr(candles, "checked_release", lambda *args: "delta")
    monkeypatch.setattr(candles, "daily_bar_layers", lambda *args: source.LAYERS)
    args = ["--as-of", str(END), "--symbol", A, "--symbol", B, "--symbol", C]
    assert dispersion.main(args) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "blocked"
    network._third_stock(db)
    assert dispersion.main(args) == 0
    full = json.loads(capsys.readouterr().out)
    assert full["status"] == "ok" and full["release"] == "delta" and full["window"] == 60
    assert len(calls) == 4 and all(opts["read_only"] for _, opts in calls[::2])
