from datetime import date, timedelta
from decimal import Decimal

import duckdb
import pytest

from app.strategies import FactorScoreSpec
from scripts.research import compare_stock_fallbacks as fb
from scripts.research.continuous_stock_replay import FEE_RATES, validate_windows
from scripts.research.dynamic_stock_universe import VERSION

D = Decimal
DAYS = [date(2020, 1, 1) + timedelta(days=i) for i in range(440)]
TEST = DAYS[fb.LONG_TRAIN:]
CONFIG = dict(
    top_n=20, signal_lag=1, rebalance_interval=20, factor_specs=[], lot_size=100,
    portfolio_constraints={}, fee_model_version="a_share_cost_v1", **dict.fromkeys(FEE_RATES, "0"),
)
SPECS = [FactorScoreSpec("momentum_20", VERSION)]


@pytest.fixture
def panel():
    with duckdb.connect() as con:
        con.execute("""
            CREATE TABLE panel AS
            SELECT CASE WHEN x IN (0,51) THEN x||'.BJ' WHEN x%2=0 THEN x||'.SZ'
                       ELSE x||'.SH' END AS symbol,
                   trade_date, (-x)::DECIMAL(24,10) AS momentum_20,
                   CASE WHEN x=5 THEN NULL ELSE (19999996+x)::DECIMAL(24,10) END AS liquidity_20,
                   (100-x)::DECIMAL(24,10) AS volatility_20,
                   x::DECIMAL(24,10) AS volume_stability_20
            FROM range(52) t(x) CROSS JOIN (SELECT unnest(?) AS trade_date)
        """, [TEST[::20]])
        yield con


def signal_weights(path, index):
    return {s.symbol: s.target_weight for s in path.signals if s.signal_date == TEST[index]}


def test_each_account_exits_own_targets_and_only_scales_positive_signals(panel, monkeypatch):
    seen = []

    def fit(candidates, evidence, train, trial):
        seen.append((train[0], train[-1]))
        assert len(train) == 260 and trial == fb.risk.CANDIDATE
        if train[0] == DAYS[60]:
            return [], dict(gate="exit")
        return SPECS, dict(gate="pass")

    monkeypatch.setattr(fb, "fit", fit)
    paths, decisions = fb.make_paths(panel, DAYS, CONFIG, [], {})
    assert seen == [(DAYS[j], DAYS[j+259]) for j in (0, 60, 120)]
    assert [x["fit"]["gate"] for x in decisions] == ["pass", "exit", "pass"]
    assert [r["replaced_by_liquidity"] for r in decisions[0]["dates"]] == [4] * 3
    assert [r["replaced_by_liquidity"] for r in decisions[1]["dates"]] == [0] * 3
    for path, windows in paths.values():
        validate_windows(windows, TEST)
        assert all(s.symbol.endswith((".SH", ".SZ")) for s in path.signals)
    plain, small, full, capped, floor = (
        paths[k][0] for k in ("exit", "reduced30", "fixed", "fixed75", "liquid")
    )
    assert signal_weights(plain, 0) == signal_weights(small, 0) == signal_weights(full, 0)
    assert set(signal_weights(plain, 60)) == set(signal_weights(plain, 40))
    assert len(signal_weights(plain, 60)) == 20 and not any(signal_weights(plain, 60).values())
    assert not signal_weights(plain, 80)
    assert set(signal_weights(small, 60)) == set(signal_weights(full, 60))
    assert sum(signal_weights(small, 60).values()) == D("0.3")
    assert sum(signal_weights(full, 60).values()) == 1
    for i in range(0, len(TEST), 20):
        assert sum(signal_weights(capped, i).values()) == D("0.75")
    assert set(signal_weights(small, 120).values()) == {0, D("0.05")}
    assert len(signal_weights(small, 120)) == 40
    assert len(signal_weights(plain, 120)) == 20
    assert "4.SZ" in signal_weights(floor, 0)
    assert {"5.SH", "3.SH"}.isdisjoint(signal_weights(floor, 0))
    assert signal_weights(full, 80) == signal_weights(floor, 80)


def test_consecutive_rejections_and_reentry_on_short_final_window(panel, monkeypatch):
    def fit(candidates, evidence, train, trial):
        if train[0] == DAYS[120]:
            return SPECS, dict(gate="pass")
        return [], dict(gate="exit")

    monkeypatch.setattr(fb, "fit", fit)
    paths, decisions = fb.make_paths(panel, DAYS[:-10], CONFIG, [], {})
    assert len(decisions) == 3
    for _, windows in paths.values():
        validate_windows(windows, TEST[:-10])
        assert len(windows[-1].days) == 50
    assert not any(s.signal_date < TEST[120] for s in paths["exit"][0].signals)
    assert sum(signal_weights(paths["reduced30"][0], 100).values()) == D("0.3")
    assert len(signal_weights(paths["fixed"][0], 120)) == 40
    assert len(signal_weights(paths["exit"][0], 120)) == 20


def test_amount_filter_is_inclusive_and_uses_signal_day_only(panel):
    names, fingerprint = fb.liquid_names(panel, TEST[0], fb.MIN_AMOUNT)
    assert "4.SZ" in names and {"3.SH", "5.SH", "51.BJ"}.isdisjoint(names)
    panel.execute("UPDATE panel SET liquidity_20=0 WHERE trade_date>?", [TEST[0]])
    assert fb.liquid_names(panel, TEST[0], fb.MIN_AMOUNT) == (names, fingerprint)
    panel.execute("UPDATE panel SET liquidity_20=19999999.9999999999 WHERE symbol='4.SZ'")
    now, key = fb.liquid_names(panel, TEST[0], fb.MIN_AMOUNT)
    assert names - now == {"4.SZ"} and key != fingerprint


def test_unusable_training_evidence_does_not_activate_a_fallback(panel, monkeypatch):
    with pytest.raises(ValueError, match="no training IC evidence"):
        fb.make_paths(panel, DAYS, CONFIG, SPECS, {"momentum_20": {}})
    monkeypatch.setattr(fb, "fit", lambda *args: ([], {"gate": "pass"}))
    with pytest.raises(ValueError, match="inconsistent"):
        fb.make_paths(panel, DAYS, CONFIG, SPECS, {})
    with pytest.raises(ValueError, match="execution contract"):
        fb.make_paths(panel, DAYS, {**CONFIG, "signal_lag": 0}, SPECS, {})


def test_concentration_is_a_compound_decomposition_and_keeps_rejections():
    assert fb.concentration({"blocked": "no fills"}) == {"blocked": "no fills"}
    periods = [
        dict(start=1, end=2, net_return=D("0.2")),
        dict(start=3, end=4, net_return=D("-0.1")),
    ]
    result = fb.concentration(dict(total=D("0.08"), periods=periods))
    assert result["best_start"] == 1 and result["best_end"] == 2
    assert result["other_windows_compounded"] == D("-0.1")
    assert result["positive_windows"] == 1
