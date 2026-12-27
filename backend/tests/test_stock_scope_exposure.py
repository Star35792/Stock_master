from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from app.backtest import EquitySnapshot, PositionSnapshot, TargetWeightSignal
from scripts.research import compare_stock_scope_exposure as scope
from scripts.research.dynamic_stock_universe import SelectionPath
from scripts.research.stock_exposure_attribution import Session, linked_effects, session_legs

DAYS = [date(2025, 1, 6) + timedelta(days=i) for i in range(5)]


def picks(rosters):
    return SelectionPath(
        signals=[
            TargetWeightSignal(DAYS[i], s, D(".5") if s != "EXIT" else D())
            for i, pair in enumerate(rosters)
            for s in pair
        ]
    )


def test_budget_uses_accepted_targets_and_its_own_exits_without_mutating_signals():
    original = picks(
        [["A.SH", "B.SZ"], ["EXIT", "B.SZ", "X.BJ"], ["X.BJ", "Y.BJ"], ["C.SH", "D.SH"], ["EXIT"]]
    )
    scoped = picks(
        [["A.SH", "B.SZ"], ["B.SZ", "C.SH"], ["C.SH", "D.SH"], ["C.SH", "D.SH"], ["EXIT"]]
    )
    before = list(scoped.signals)
    scaled, budgets = scope.budget_path(original, scoped, 2)
    assert [b["budget"] for b in budgets] == [1, D(".5"), 0, 1]
    assert [(s.symbol, s.target_weight) for s in scaled.signals] == [
        ("A.SH", D(".5")),
        ("B.SZ", D(".5")),
        ("A.SH", 0),
        ("B.SZ", D(".25")),
        ("C.SH", D(".25")),
        ("B.SZ", 0),
        ("C.SH", 0),
        ("C.SH", D(".5")),
        ("D.SH", D(".5")),
        ("C.SH", 0),
        ("D.SH", 0),
    ]
    assert not scaled.previous and scoped.signals == before
    prefix, _ = scope.budget_path(picks([["A.SH", "B.SZ"]]), picks([["A.SH", "B.SZ"]]), 2)
    assert prefix.signals == scaled.signals[:2]


def test_misaligned_or_incomplete_budget_inputs_fail_closed():
    pair = picks([["A.SH", "B.SZ"]])
    with pytest.raises(ValueError, match="unique equal-weight"):
        scope.budget_path(picks([["A.SH", "A.SH"]]), pair, 2)
    with pytest.raises(ValueError, match="missing SH/SZ"):
        scope.budget_path(pair, SelectionPath(), 2)
    for trial in (["A.SH", "B.BJ"], ["A.SH"], ["A.SH", "A.SH"]):
        with pytest.raises(ValueError, match="paired equal-weight"):
            scope.budget_path(pair, picks([trial]), 2)


def session(i, before, capital, gain, cost=0):
    return Session(
        DAYS[i],
        D(before),
        D(before) + D(gain) - D(cost),
        D(),
        D(),
        D(capital),
        D(gain),
        D(cost),
        D(),
    )


def test_geometric_link_is_symmetric_over_two_opposite_moves():
    base = [session(0, 100, 50, 10), session(1, 110, 55, -11)]
    trial = [session(0, 100, 100, 20), session(1, 120, 60, -6)]
    # Day one adds 10 percentage points entirely from exposure. The second
    # day's returns are -10% vs -5%, entirely from composition.
    result = linked_effects(base, trial)
    assert result["net_delta"] == D(".15")
    assert result["exposure"] == D(".0925")
    assert result["mix"] == D(".0575")
    reverse = linked_effects(trial, base)
    for name, value in result["components"].items():
        assert reverse["components"][name] == -value
    assert set(linked_effects(trial, trial)["components"].values()) == {D()}
    assert linked_effects(base[1:], trial[1:])["net_delta"] == D(".05")


def test_zero_and_gapped_exposure_with_explicit_costs():
    result = linked_effects([session(0, 100, 0, 0)], [session(0, 100, 120, 12, 2)])
    assert result["net_delta"] == D(".1")
    assert result["mix"] == 0 and result["exposure"] == D(".12")
    assert result["costs"] == D("-.02")
    assert result["midpoint_mix"] == 0 and result["midpoint_exposure"] == D(".12")
    with pytest.raises(ValueError, match="without exposure"):
        linked_effects([session(0, 100, 0, 2)], [session(0, 100, 100, 0)])


def test_midpoint_reallocates_only_the_interaction():
    base = [session(0, 100, 40, 4)]
    trial = [session(0, 100, 60, 12, 1)]
    result = linked_effects(base, trial)
    assert result["mix"] == result["exposure"] == D(".04")
    assert result["midpoint_mix"] == D(".05")
    assert result["midpoint_exposure"] == D(".03")
    reverse = linked_effects(trial, base)
    for key in ("midpoint_mix", "midpoint_exposure", "costs", "net_delta"):
        assert reverse[key] == -result[key]


def test_zero_budget_is_distinct_from_failed_training(monkeypatch):
    original = picks([["A.BJ", "B.BJ"]])
    scoped = picks([["A.SH", "B.SZ"]])
    monkeypatch.setattr(scope.risk, "CANDIDATE", SimpleNamespace(top_n=2))
    monkeypatch.setattr(scope, "LONG_TRAIN", 0)
    monkeypatch.setattr(scope.replay, "control_digest", lambda *a: "control")
    config = dict(lot_size=100, fee_model_version="v", portfolio_constraints={})
    monkeypatch.setattr(
        scope.risk, "prepare_period", lambda *a: (None, "control", DAYS, config, [], {})
    )
    paths = {"candidate": (original, [], []), "sh_sz": (scoped, [], [])}
    monkeypatch.setattr(scope.risk, "scope_paths", lambda *a: (paths, {}))

    def evaluate(con, path, windows, **kwargs):
        assert path.signals
        return {k: {"blocked": "no fills"} for k in scope.portfolios.COSTS}

    monkeypatch.setattr(scope.portfolios, "evaluate", evaluate)
    info = scope.compare(None, None, SimpleNamespace(end=DAYS[-1]))
    assert all(
        r == {"blocked": "zero SH/SZ budget on all signals"}
        for r in info["accounts"]["budget"]["reports"].values()
    )


def test_different_dates_discontinuous_nav_and_incorrect_daily_pnl_fail_closed():
    first = session(0, 100, 50, 1)
    rest = session(1, 101, 50, 1)
    for bad in (
        first,
        rest._replace(day=DAYS[2]),
        rest._replace(after=D(114)),
        session(1, 102, 50, 1),
    ):
        with pytest.raises(ValueError, match="unpaired|unreconciled"):
            linked_effects([first, rest], [first, bad])
    with pytest.raises(ValueError):
        linked_effects([first, rest], [first])


@pytest.mark.parametrize("kind", ["suspended", "frozen", "unknown"])
def test_carried_marks_require_an_authorized_gap(kind):
    key = "A", DAYS[1]
    inputs = SimpleNamespace(
        events={},
        quotes={("A", DAYS[0]): SimpleNamespace(open=D(10), close=D(10))},
        suspended_days={key} if kind == "suspended" else set(),
        marks={key: object()} if kind == "frozen" else {},
    )
    result = SimpleNamespace(
        initial_cash=D(100),
        positions=[PositionSnapshot(d, "A", 10, D(10), D(100)) for d in DAYS[:2]],
        trades=[
            SimpleNamespace(
                symbol="A", trade_date=DAYS[0], quantity=10, side="buy", reference_price=D(10)
            )
        ],
        equity_curve=[EquitySnapshot(d, D(), D(100), D(100)) for d in DAYS[:2]],
    )
    daily = {d: {} for d in DAYS[:2]}
    if kind == "unknown":
        with pytest.raises(ValueError, match="missing opening mark"):
            session_legs(result, inputs, daily)
    else:
        _, carried = session_legs(result, inputs, daily)
        assert carried.prior_value == carried.invested_open == 100
        assert carried.overnight_pnl == carried.intraday_pnl == 0


def test_blocked_pair_has_no_implied_attribution():
    left = {"reports": {"stress": {"blocked": "no fills"}}}
    right = {"reports": {"stress": {}}}
    assert scope.pair(left, right, "stress", []) == {"blocked": ["no fills", None]}


def test_pair_keeps_refit_day_returns_and_excludes_the_peak_day():
    def account(legs):
        periods = [dict(start=s.day, end=s.day, net_return=s.after / s.before - 1) for s in legs]
        report = dict(
            periods=periods,
            total=legs[-1].after / legs[0].before - 1,
            drawdown=periods[-1]["net_return"],
            two_sided_turnover=D(1),
            fees={},
            dividend_tax=D(),
            attribution=dict(
                legs=legs,
                own=dict(start=DAYS[0], end=DAYS[1], net_return=periods[-1]["net_return"]),
            ),
        )
        return dict(
            reports={"adjacent": report},
            windows=[dict(test=[s.day, s.day], gate="pass") for s in legs],
        )

    left = account([session(0, 100, 50, 10), session(1, 110, 55, -11)])
    right = account([session(0, 100, 100, 20), session(1, 120, 60, -6)])
    result = scope.pair(left, right, "adjacent", DAYS[:2])
    assert result["effects"]["net_delta"] == D(".15")
    assert [w["net_delta"] for w in result["windows"]] == [D(".1"), D(".05")]
    interval = result["base_drawdown_interval"]
    assert interval["base_return"] == D("-.1")
    assert interval["effects"]["first"] == DAYS[1]
    assert interval["effects"]["net_delta"] == D(".05")
    right["reports"]["adjacent"]["periods"][1]["net_return"] = D(0)
    with pytest.raises(ValueError, match="window attribution mismatch"):
        scope.pair(left, right, "adjacent", DAYS[:2])
