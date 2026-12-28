from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.backtest import TargetWeightSignal
from scripts.research import compare_stock_exposure_rules as study
from scripts.research.dynamic_stock_universe import SelectionPath

D = Decimal
DAYS = [date(2017, 11, 20) + timedelta(days=i) for i in range(2210)]


def row(i, gate="pass", positive=50):
    refit = DAYS[i//60*60]
    return dict(
        day=DAYS[i], refit=refit, cutoff=refit-timedelta(days=1),
        secondary=gate, primary="pass", positive=positive, observed=100,
        switched=i == 20,
    )


def test_half_is_not_narrow_and_the_short_gate_does_not_replace_breadth():
    for gate in ("pass", "exit"):
        for positive in (49, 50, 51):
            q = row(0, gate, positive)
            budgets = study.rule_budgets(q)
            assert budgets["full"] == 1 and budgets["fixed75"] == D(".75")
            assert budgets["reject30"] == (D(".3") if gate == "exit" else 1)
            assert budgets["joint30"] == (D(".3") if gate == "exit" and positive < 50 else 1)
            assert budgets["breadth30"] == (D(".3") if positive < 50 else 1)
            assert budgets["breadth50"] == (D(".5") if positive < 50 else 1)
    for bad in (dict(secondary="skip"), dict(cutoff=DAYS[0]), dict(observed=0, positive=0)):
        with pytest.raises(ValueError):
            study.rule_budgets({**row(0), **bad})


def test_only_positive_weights_change_and_the_reference_budget_is_checked():
    rows = [row(0, "exit", 40), row(20, "exit", 70)]
    signals = [TargetWeightSignal(DAYS[0], f"{i:06d}.SZ", D(".05")) for i in range(20)]
    signals += [TargetWeightSignal(DAYS[20], "000000.SZ", D(0))]
    signals += [TargetWeightSignal(DAYS[20], f"{i:06d}.SZ", D(".05")) for i in range(1, 21)]
    path = SelectionPath(signals=signals)
    trials = study.budget_paths(path, rows, "style")
    assert trials["style"] is path and len(trials) == 6
    for key, trial in trials.items():
        assert [s.symbol for s in trial.signals] == [s.symbol for s in signals]
        assert trial.signals[20] is signals[20]
        for q in rows:
            expected = study.rule_budgets(q)[study.GROUPS["style"][key]]
            basket = [s for s in trial.signals if s.signal_date == q["day"] and s.target_weight]
            assert len(basket) == 20 and all(s.target_weight == expected/20 for s in basket)
    with pytest.raises(ValueError, match="reference budget"):
        study.budget_paths(path, rows, "baseline")
    baseline = trials["style_reject30"]
    recovered = study.budget_paths(baseline, rows, "baseline")["baseline_full"]
    assert recovered.signals == signals
    contracts = study.budget_contracts(("style", "baseline"), rows)
    assert contracts["style_reject30"]["targets"] == contracts["baseline"]["targets"]
    assert contracts["style"]["budget_sha256"] == contracts["baseline_full"]["budget_sha256"]
    assert contracts["style_joint30"]["targets"] == {"reject_narrow": D(".30"), "reject_wide": 1}
    for broken in (signals[1:], [*signals[:-1], replace(signals[-1], target_weight=D(".04"))]):
        with pytest.raises(ValueError, match="reference budget"):
            study.budget_paths(SelectionPath(signals=broken), rows, "style")


def test_regular_grid_includes_the_first_ten_recent_sessions_in_the_previous_refit():
    rows = [row(i, "exit" if i < 60 else "pass") for i in range(0, len(DAYS), 20)]
    cells = study.validate_grid(DAYS, rows)
    assert cells["reject_wide"]["signals"] == 3
    assert cells["pass_wide"]["distinct_refits"] == 36
    assert rows[99]["day"] == DAYS[1980] and rows[-1]["day"] == DAYS[2200]
    for bad in ({**rows[99], "cutoff": DAYS[1978]}, {**rows[99], "refit": DAYS[1970]}):
        with pytest.raises(ValueError):
            study.validate_grid(DAYS, [*rows[:99], bad, *rows[100:]])
    with pytest.raises(ValueError, match="shifted signal"):
        study.validate_grid(DAYS, rows[:-1])
    with pytest.raises(ValueError, match="unexpected continuity"):
        study.study.prepare_study(None, None, periods=("earliest",))


def test_new_signal_does_not_inherit_old_position_profit_or_reset_losses():
    rows = [row(0, "exit", 40), row(20)]
    nav = [D("100")]*20 + [D("120"), D("90")]
    actual = study.cycle_returns(DAYS[:22], nav, rows)
    assert actual["cells"] == {"reject_narrow": D(".2"), "pass_wide": D("-.25")}
    assert actual["by_switch"] == {"False": D(".2"), "True": D("-.25")}
    assert study.segments(nav, (20, 2))[-1] == {"total": D("-.10"), "drawdown": D("-.25")}
    with pytest.raises(ValueError, match="segment length"):
        study.segments(nav, (20, 1))
    with pytest.raises(ValueError, match="calendar"):
        study.cycle_returns(DAYS[:21], nav, rows)


def test_prefix_ends_before_first_later_fill_and_tail_does_not_reset_it():
    curve = [
        SimpleNamespace(trade_date=d, total_equity=D(100 if i < 600 else 90), market_value=D(0))
        for i, d in enumerate(DAYS)
    ]
    trade = SimpleNamespace(trade_date=DAYS[600], side="buy", symbol="688000.SH", quantity=100)
    result = SimpleNamespace(
        initial_cash=D(100), equity_curve=curve, trades=[trade], execution_events=[],
    )
    rows = [row(i) for i in range(0, len(DAYS), 20)]
    info = study.diagnostics(result, DAYS, rows)
    assert info["prefix"]["trades"] == 0 and info["prefix"]["flat_at_initial_cash"]
    assert info["segments"][1]["total"] == D("-.1")
    assert info["small_star_buys"] == 1
    result.trades = []
    info = study.diagnostics(result, DAYS, rows)
    assert info["segments"] is None and info["attribution"] is None
    with pytest.raises(ValueError, match="unexpected exposure groups"):
        study.run(("baseline", "baseline"))
