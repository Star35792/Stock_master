from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as NS

import duckdb
import pytest

from scripts.research import challenge_stock_rejection_phases as trial

DAYS = [date(2022, 12, 1) + timedelta(days=i) for i in range(220)]
CONFIG = dict(top_n=20, rebalance_interval=20, signal_lag=1)
POLICY = NS(ic_horizon=20)
CANDIDATES = trial.ref.BALANCED
EVIDENCE = {spec.factor_name: dict.fromkeys(DAYS, D("0.1")) for spec in CANDIDATES}


def test_phase_shifts_both_grids_keeps_cash_prefix_and_last_unfillable_close(monkeypatch):
    trains = []

    def choose(candidates, evidence, train, policy):
        trains.append(train)
        if len(trains) == 1:
            raise trial.InsufficientTrainingFactors("gate")
        return NS(selected_specs=CANDIDATES[:1], summary=lambda: ["liquidity_20"])

    monkeypatch.setattr(trial, "select_window", choose)
    with duckdb.connect() as db:
        db.execute("""
            CREATE TABLE panel AS
            SELECT i::VARCHAR AS symbol, d AS trade_date, i::DECIMAL AS liquidity_20,
                i::DECIMAL AS volatility_20, (31-i)::DECIMAL AS volume_stability_20
            FROM range(1, 31) AS t(i) CROSS JOIN (SELECT unnest(?) AS d)
        """, [DAYS])
        paths, windows, decisions = trial.build_paths(
            db, DAYS, CONFIG, CANDIDATES, EVIDENCE, POLICY, 19,
        )
    assert trains == [DAYS[19:139], DAYS[79:199]]
    assert [d["last_label_start"] for d in decisions] == [DAYS[118], DAYS[178]]
    assert [d["first"] for d in decisions] == [DAYS[139], DAYS[199]]
    assert [d["gate"] for d in decisions] == ["rejected", "pass"]
    assert [d for w in windows for d in w.days] == DAYS[120:]
    assert [d for w in windows for d in w.dates] == DAYS[139::20]
    assert windows[-1].dates[-1] == DAYS[-1]
    assert paths[trial.NAMES[0]].signals != paths[trial.NAMES[1]].signals
    for path in paths.values():
        assert sorted({s.signal_date for s in path.signals}) == DAYS[139::20]
        targets = [
            sum(s.target_weight for s in path.signals if s.signal_date == d)
            for d in DAYS[139::20]
        ]
        assert targets == [D(".3")]*3 + [1, 1]
    assert paths[trial.NAMES[0]].previous == paths[trial.NAMES[1]].previous


def test_absent_mature_ics_wrong_horizon_and_invalid_training_are_not_fallbacks(monkeypatch):
    future_only = {s.factor_name: {DAYS[100]: D(1)} for s in CANDIDATES}
    for data, policy in ((future_only, POLICY), (EVIDENCE, NS(ic_horizon=1))):
        with pytest.raises(ValueError, match="incomplete training"):
            trial.fit(CANDIDATES, data, DAYS[:120], policy)

    def fail(*args):
        raise ValueError("missing input")

    monkeypatch.setattr(trial, "select_window", fail)
    with pytest.raises(ValueError, match="missing input"):
        trial.fit(CANDIDATES, EVIDENCE, DAYS[:120], POLICY)


@pytest.mark.parametrize("offset,days,config", [
    (-1, DAYS, CONFIG), (21, DAYS, CONFIG), (1, DAYS[:121], CONFIG),
    (0, DAYS[:-1]+DAYS[-2:], CONFIG), (20, DAYS, {**CONFIG, "signal_lag": 0}),
])
def test_reject_invalid_schedule_before_query(offset, days, config):
    with pytest.raises(ValueError, match="timing contract"):
        trial.build_paths(None, days, config, CANDIDATES, EVIDENCE, POLICY, offset)


def test_shift_20_reported_separately_and_blocks_excluded_from_pair_count():
    def row(i):
        delta = dict(total_delta=D(i-10), drawdown_delta=D(1), two_sided_turnover_delta=D(-1))
        return dict(offset=i, deltas={"s": {"blocked": ["no fills", None]} if i == 0 else delta})

    rows = [row(i) for i in range(21)]
    assert trial.summarize(rows, "s") == dict(
        paired=19, blocked=1, wins=9, ties=1, median=D(0), worst=-9, best=9,
        lower_turnover=19, shallower_drawdown=19, shift_20=10,
    )
    with pytest.raises(ValueError, match="require all"):
        trial.summarize(rows[:-1], "s")
    blocked = [dict(offset=i, deltas={"s": dict(blocked=["no fills"]*2)}) for i in range(21)]
    assert trial.summarize(blocked, "s")["median"] is None


def test_preparation_extends_evidence_cutoff_only_when_requested(monkeypatch):
    ref = trial.ref
    for name in ("prepare_market", "control_digest"):
        monkeypatch.setattr(ref.replay, name, lambda *args: None)
    monkeypatch.setattr(ref.replay, "reference_days", lambda con: DAYS)
    monkeypatch.setattr(ref.replay, "baseline", lambda *args: (CONFIG, CANDIDATES, None))
    monkeypatch.setattr(ref, "build_history", lambda *args, **kw: None)
    monkeypatch.setattr(ref, "period_days", lambda *args: DAYS)
    monkeypatch.setattr(ref, "daily_ics", lambda con, a, b, horizon: (a, b, horizon))
    con = NS(execute=lambda sql: NS(fetchall=lambda: []))
    period = NS(history=DAYS[0], end=DAYS[-1], sessions=100)
    for kwargs, end in (({}, DAYS[179]), ({"all_refits": True}, DAYS[-2])):
        result = ref.prepare_panel(con, None, period, selection_policy="training_ic_v2", **kwargs)
        assert result[5] == (DAYS[0], end, 20)
