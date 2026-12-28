from datetime import date, timedelta
from decimal import Decimal

import duckdb
import pytest

from app.strategies import FactorScoreSpec, MultiFactorStrategy
from scripts.research import (
    compare_stock_gate_effects as effects,
    compare_stock_risk_filters as risk,
)
from scripts.research.continuous_stock_replay import FEE_RATES
from scripts.research.dynamic_stock_universe import VERSION, SelectionPath, decisions

DAYS = [date(2020, 1, 1) + timedelta(days=i) for i in range(600)]
CONFIG = dict(
    top_n=1, rebalance_interval=20, factor_specs=[], lot_size=100, portfolio_constraints={},
    fee_model_version="a_share_cost_v1", **dict.fromkeys(FEE_RATES, "0"),
)
SPECS = [FactorScoreSpec(k, VERSION) for k in ("ret_1d", "ma_gap_5", "momentum_5")]


@pytest.fixture
def panel():
    with duckdb.connect() as con:
        con.execute("""
            ATTACH ':memory:' AS control;
            CREATE SCHEMA control.market;
            CREATE TABLE panel AS
            SELECT symbol, trade_date, v AS ret_1d, v AS ma_gap_5, v AS momentum_5,
                v AS liquidity_20, v AS volatility_20, v AS volume_stability_20,
                CASE WHEN v=5 THEN 0 WHEN v=6 THEN NULL ELSE 1 END AS momentum_60
            FROM (VALUES ('A',1.0), ('B',2), ('C',3), ('D',4), ('E',5), ('F',6), ('G',7), ('H',8))
                 t(symbol,v) CROSS JOIN (SELECT unnest(?) trade_date)
        """, [DAYS])
        con.execute("""
            CREATE TABLE control.market.security_status_event AS
            SELECT symbol, trade_date, 'normal' AS status, 'test' AS source_name, 1 AS batch_id
            FROM panel
        """)
        yield con


def test_filters_require_same_day_complete_data_preserve_full_ranks_and_ignore_future(panel):
    panel.execute("""
        UPDATE control.market.security_status_event SET status='st' WHERE symbol='C';
        UPDATE control.market.security_status_event SET batch_id=NULL WHERE symbol='G';
        DELETE FROM control.market.security_status_event WHERE symbol='B';
        INSERT INTO control.market.security_status_event
        SELECT symbol, trade_date, 'st', 'other', 2 FROM panel WHERE symbol='H'
    """)
    filters, fingerprint, breadth = risk.screens(panel, DAYS[0])
    assert breadth == (6, 7)
    assert filters == {
        "normal": set("ADEF"), "guard": set("DEF"), "trend": {"D"}, "price_trend": set("CD"),
    }
    strategy = MultiFactorStrategy(top_n=1)
    ranking = risk.rank_day(panel, SPECS, DAYS[0], strategy)
    path = SelectionPath(previous={"C"})
    risk.append_targets(strategy, path, ranking, filters["trend"])
    assert [(s.symbol, s.target_weight) for s in path.signals] == [("C", 0), ("D", 1)]
    assert ranking.ranked[0] == "H"
    panel.execute("DELETE FROM panel WHERE trade_date>?", [DAYS[0]])
    panel.execute("DELETE FROM control.market.security_status_event WHERE trade_date>?", [DAYS[0]])
    assert risk.screens(panel, DAYS[0]) == (filters, fingerprint, breadth)
    with pytest.raises(ValueError, match="insufficient eligible"):
        risk.append_targets(strategy, path, ranking, set())


def test_split_does_not_double_weight_overlapping_names():
    filters = {"normal": set("BCDEFG"), "trend": set("BDFG")}
    assert risk.split_picks("ABCDEFG", filters, 4) == set("BCDF")


def test_breadth_only_halves_below_half_and_rejects_missing_sample():
    assert risk.breadth_weight(2, 5) == Decimal("0.5")
    assert risk.breadth_weight(2, 4) == 1
    with pytest.raises(ValueError, match="invalid breadth"):
        risk.breadth_weight(0, 0)


def test_window_exit_is_an_order_only_once_and_final_short_window_is_kept(panel):
    # Only the first window has enough observations to fit. Match the original
    # ranking and ensure that both funded and reduced targets exit identically.
    panel.execute("UPDATE panel SET momentum_60=-1 WHERE symbol IN ('A','B','G','H')")
    evidence = {
        s.factor_name: {d: Decimal("0.2") + Decimal(i % 2) / 10 for i, d in enumerate(DAYS[:60])}
        for s in SPECS
    }
    for series in evidence.values():
        series[DAYS[120]] = series[DAYS[180]] = Decimal("0.1")
    windows, info, paths = risk.make_paths(panel, DAYS[:290], CONFIG, SPECS, evidence)
    assert [len(w.days) for w in windows] == [60, 60, 50]
    assert [row["gate"] for row in info] == ["pass", "exit", "exit"]
    assert windows[-1].dates == [DAYS[240], DAYS[260], DAYS[280]]
    assert paths["plain"].signals[:-1] == decisions(panel, SPECS, windows[0].dates, 1)[0]
    assert [s.target_weight for s in paths["breadth"].signals] == [Decimal("0.5")] * 3 + [0]
    assert paths["breadth"].signals[-1] == paths["plain"].signals[-1]
    for path in paths.values():
        assert not path.previous
        assert [(s.signal_date, s.symbol) for s in path.signals if not s.target_weight] == [
            (DAYS[180], path.signals[2].symbol)
        ]


def test_missing_or_bad_training_evidence_cannot_be_reported_as_a_gate_exit(panel, monkeypatch):
    evidence = {s.factor_name: {DAYS[119]: Decimal(1)} for s in SPECS}
    with pytest.raises(ValueError, match="no training IC"):
        risk.make_paths(panel, DAYS[:180], CONFIG, SPECS, evidence)
    evidence["ret_1d"][DAYS[0]] = Decimal(1)

    def invalid(*args):
        raise ValueError("invalid contract")

    monkeypatch.setattr(risk, "select_window", invalid)
    with pytest.raises(ValueError, match="invalid contract"):
        risk.make_paths(panel, DAYS[:180], CONFIG, SPECS, evidence)


@pytest.mark.parametrize("horizon", [5, 20])
def test_only_labels_mature_by_each_refit_may_count_or_trigger_fallback(panel, horizon):
    policy = risk.build_training_selection_policy("training_ic_v2", ic_horizon=horizon)
    first_unavailable = risk.TRAIN - horizon

    def run(dates, sessions):
        evidence = {s.factor_name: dict.fromkeys(dates, Decimal("0.1")) for s in SPECS}
        return risk.make_paths(
            panel, sessions, CONFIG, SPECS, evidence, policy, gate_fallback="reduced30",
        )

    with pytest.raises(ValueError, match="no training IC"):
        run(DAYS[first_unavailable:risk.TRAIN], DAYS[:180])

    # The final mature label ends on the training cutoff. Later refits
    # precompute more labels but must not change this window's gate or targets.
    available = DAYS[first_unavailable - 1:first_unavailable]
    _, short, paths = run(available, DAYS[:180])
    _, long, extended = run(DAYS[first_unavailable - 1:180], DAYS[:240])
    assert short[0] == long[0]
    assert set(short[0]["observations"].values()) == {1}
    assert short[0]["gate"] == "fallback_reduced30"
    assert set(long[1]["observations"].values()) == {61}
    for name, path in paths.items():
        assert path.signals == [s for s in extended[name].signals if s.signal_date < DAYS[180]]


def test_gate_fallback_rides_fixed_comparator_at_reduced_weight(panel):
    # Same evidence shape as the exit test: windows 2/3 fail the gate. With
    # reduced30 they must ride the fixed BALANCED comparator at 30% weight
    # instead of sitting in cash for 110 sessions.
    panel.execute("UPDATE panel SET momentum_60=-1 WHERE symbol IN ('A','B','G','H')")
    evidence = {
        s.factor_name: {d: Decimal("0.2") + Decimal(i % 2) / 10 for i, d in enumerate(DAYS[:60])}
        for s in SPECS
    }
    for series in evidence.values():
        series[DAYS[120]] = series[DAYS[180]] = Decimal("0.1")
    windows, info, paths = risk.make_paths(
        panel, DAYS[:290], CONFIG, SPECS, evidence, gate_fallback="reduced30"
    )
    assert [row["gate"] for row in info] == ["pass", "fallback_reduced30", "fallback_reduced30"]
    assert info[1]["fallback_scale"] == "0.3"
    assert windows[1].specs == risk.BALANCED
    plain = paths["plain"].signals
    reduced = [s for s in plain if s.signal_date >= DAYS[180] and s.target_weight > 0]
    assert reduced and all(s.target_weight == Decimal("0.3") for s in reduced)
    # The fixed comparator itself stays unscaled for paired attribution.
    assert all(s.target_weight == 1 for s in paths["balanced"].signals if s.target_weight > 0)
    with pytest.raises(ValueError, match="unknown gate_fallback"):
        risk.make_paths(panel, DAYS[:290], CONFIG, SPECS, evidence, gate_fallback="magic")


def test_period_requires_complete_sessions_and_factor_warmup(panel):
    panel.execute("CREATE TABLE sessions AS SELECT unnest(?) AS trade_date", [DAYS])
    period = risk.Period(DAYS[0], DAYS[190], DAYS[-1], 410)
    assert risk.period_days(panel, period) == DAYS[70:]
    panel.execute("DELETE FROM sessions WHERE trade_date=?", [DAYS[240]])
    with pytest.raises(ValueError, match="incomplete session grid"):
        risk.period_days(panel, period)


def test_all_rejected_gates_preserve_fixed_targets_without_normal_screen(panel):
    panel.execute("UPDATE control.market.security_status_event SET status='st' WHERE symbol='H'")
    policy = risk.build_training_selection_policy("training_ic_v2", ic_horizon=20)
    evidence = {s.factor_name: {DAYS[i]: Decimal(1) for i in (0, 60)} for s in SPECS}
    paths, decisions = effects.v2_paths(panel, DAYS[:240], CONFIG, SPECS, policy, evidence)
    assert [row["gate"] for row in decisions] == ["fallback_reduced30"] * 2
    assert not paths["exit"][0].signals
    for original, fixed in (("fixed", "balanced"), ("reduced30", "balanced30")):
        a, b = paths[original][0].signals, paths[fixed][0].signals
        assert len(a) == 6 and a == b
        assert risk.replay.digest(a) == risk.replay.digest(b)
        assert effects.target_digest(a) == effects.target_digest(b)
    assert paths["balanced"][0].signals[0].symbol == "H"
    assert paths["normal"][0].signals[0].symbol != "H"


def test_comparison_excludes_incomplete_accounts_and_counts_only_matching_windows():
    def account(gain):
        return {
            "adjacent": dict(
                total=gain, drawdown=-Decimal("0.10"), sharpe=None, no_fills=False,
                trades=2, average_exposure=Decimal("0.5"), two_sided_turnover=Decimal(1),
                periods=[dict(start=DAYS[0], end=DAYS[1], net_return=gain)],
            ),
            "stress": {"blocked": "unsettled"},
        }

    accounts = {
        "plain": account(Decimal("-0.01")), "trend": account(Decimal("0.02")),
        "unsettled": {"adjacent": {"blocked": "missing ex-date quote"}},
        "cash": {"adjacent": {"no_fills": True}},
    }
    rows = risk.paired_results(accounts)
    assert rows["trend"]["total_delta"] == Decimal("0.03")
    assert rows["trend"]["better_windows"] == 1
    assert rows["trend"]["stress_total"] is None
    assert rows["cash"] == {"blocked": "no fills"}
    assert rows["unsettled"] == {"blocked": "missing ex-date quote"}
    accounts["plain"]["adjacent"]["periods"][0]["end"] = DAYS[2]
    with pytest.raises(ValueError, match="unpaired"):
        risk.paired_results(accounts)
    accounts["plain"] = accounts["cash"]
    assert "total_delta" not in risk.paired_results(accounts)["trend"]
