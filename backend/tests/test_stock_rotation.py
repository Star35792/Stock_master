from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from math import prod
from types import SimpleNamespace

import pytest

from scripts.research import (
    compare_stock_rotation as study,
    stock_rotation as rotation,
    stock_rotation_attribution as effects,
    validate_stock_continuity as ledger,
    validate_stock_schedule as schedule,
)

D = Decimal
DAYS = [date(2017, 10, 31)+timedelta(days=i) for i in range(2210)]
CONFIG = dict(top_n=20, rebalance_interval=20, signal_lag=1)


def ranking(i):
    def group(n):
        return tuple(f"{(i*100+j+n)%999999:06d}.SH" for j in range(40))

    return schedule.Ranking(group(0), group(40), group(60), group(20)[:20], True, i % 17 == 0)


def test_clocks_are_causal_and_do_not_fold_the_second_refit_modulo_twenty():
    for p in range(20):
        for v in rotation.TRIALS:
            ticks = rotation.clock(v, p, 240)
            assert all(0 <= t.refit <= t.observation <= t.session < 240 for t in ticks)
            assert ticks[0] == rotation.Clock(p, p, p)
            assert len(ticks) == (12 if v == "sync" else 24 if p < 10 else 23)
            if v == "independent":
                assert ticks[1].refit == p+10
                assert ticks[7].refit == p+70
            if v == "deferred":
                assert ticks[1].observation == p and ticks[2].observation == p+20
    # Recreate real segment edges even with a synthetic trading grid.
    dates = list(DAYS)
    offsets = [0, 600, 1200, 1560, 1970, 2210]
    for i, name in enumerate(study.exposure.PERIODS):
        original = study.ref.PERIODS[name]
        assert original.start < original.end
        a, b = offsets[i:i+2]
        dates[a:b] = [original.start+timedelta(days=j) for j in range(b-a-1)] + [original.end]
    aligned = study.aligned_periods(dates)
    assert aligned["bridge"].end == dates[1979] and aligned["bridge"].sessions == 420
    assert aligned["recent"].start == dates[1980] and aligned["recent"].sessions == 230
    blocks = [0, 600, 1200, 1560, 1980, 2210]
    assert all(
        any(a <= f <= i < b for a, b in zip(blocks, blocks[1:], strict=False))
        for f, i in rotation.required_rankings([0], len(DAYS))
    )
    with pytest.raises(ValueError, match="boundary"):
        study.aligned_periods(DAYS)
    with pytest.raises(ValueError, match="clock"):
        rotation.clock("unregistered", 0, 240)


def test_original_clocks_reproduce_prior_schedules_and_frozen_names_ignore_later_data():
    days = DAYS[:240]
    rankings = {
        pair: ranking(pair[1]+10*pair[0]) for pair in rotation.required_rankings(range(20), 240)
    }
    for p in range(20):
        paths = {}
        for name in rotation.TRIALS:
            result, windows, info = rotation.path(days, CONFIG, rankings, name, p)
            paths[name] = ledger.positive_baskets(result)
            assert all(len(b) == 20 and sum(b.values()) == 1 for b in paths[name].values())
            assert [d for w in windows for d in w.days] == days
            if name == "sync" or (name == "independent" and p < 10):
                prior, *_ = schedule.phase_paths(
                    days, CONFIG, rankings, "style", p, p, stagger=name == "independent",
                )
                assert result.signals == prior.signals
            if name == "deferred":
                assert info["final_half_outside"] == (p >= 10)
                assert info["last_signal_has_next_session"] == (p not in {9, 19})
                assert info["max_new_after_entry"] <= 10
        for i in range(p, 240, 20):
            batch = paths["sync"][days[i]]
            assert paths["resize"][days[i]] == batch
            if i > p:
                old = paths["sync"][days[i-20]]
                delayed = paths["deferred"][days[i]]
                assert set(delayed) <= set(old) | set(batch)
                assert len(set(delayed) & set(old)) >= 10
            if i+10 < 240:
                assert paths["resize"][days[i+10]] == paths["deferred"][days[i+10]] == batch
    before = rotation.path(days, CONFIG, rankings, "deferred", 0)[0]
    rankings[0, 10] = ranking(421)
    assert before == rotation.path(days, CONFIG, rankings, "deferred", 0)[0]


def test_half_delayed_prefers_even_ranks_and_stays_in_pool_when_the_sources_overlap():
    a, b = rotation.ordered_twenty(ranking(1))
    c, d = rotation.ordered_twenty(ranking(2))
    selected, preserved, n = rotation.half_delayed((a, b), (c, d))
    assert selected == set(a[1::2]+b[1::2]+c[::2]+d[::2]) and n == 0
    assert preserved == set(a[1::2]+b[1::2])
    current = sorted(preserved)
    selected, kept, n = rotation.half_delayed((a, b), (current, d))
    assert n == 5 and selected == kept | set(d)
    with pytest.raises(ValueError, match="exactly half"):
        rotation.half_delayed((a, b), (current, current))


def test_common_budget_keeps_primary_gate_even_when_the_other_half_refits():
    days = DAYS[:240]
    ranks = {
        (f, i): replace(ranking(i), gate=f != 70)
        for f, i in rotation.required_rankings([10], 240)
    }
    for name in rotation.TRIALS:
        source, windows, _ = rotation.path(days, CONFIG, ranks, name, 10)
        trial = rotation.with_common_budget(source, days, ranks, 10)
        for s, t in zip(source.signals, trial.signals, strict=True):
            rate = D(".30") if days[70] <= s.signal_date < days[130] else D(1)
            assert t == replace(s, target_weight=s.target_weight*rate)
        for offset in (-1, 1, 240):
            with pytest.raises(ValueError, match="offset"):
                study.portfolios.evaluate_budgets(
                    None, {"trial": trial}, windows, scenarios=("adjacent",),
                    batch_size=1, markets=None, signal_offset=offset,
                )


def sample(values, exposure, trading):
    dates = tuple(DAYS[:len(values)])
    weights = tuple({"a": w} if w else {} for w in exposure)
    return effects.Ledger(
        dates, tuple(map(D, values)), tuple(exposure), weights, frozenset(trading),
    )


def test_diagnostics_use_yesterday_exposure_and_remove_both_legs_of_the_same_dates():
    market = SimpleNamespace(days=tuple(DAYS[:43]), levels=[D(100)]*2+[D(110)]*41)
    base = sample([100]*2+[102]*20+[110]*21, [D(0)]+[D(".2")]*42, [DAYS[1], DAYS[22]])
    trial = sample([100]*2+[107]*20+[120]*21, [D(0), D(".7")]+[D(".2")]*41, [DAYS[2]])
    pair = effects.paired(base, trial, {"csi300": market}, 0)
    assert pair["relative"] == D("1.2")/D("1.1")-1
    assert pair["common_complete"] == 2 and pair["tail_intervals"] == 2
    assert pair["prior_weight_overlap"] == D(".2")*41/42
    assert pair["days"]["contributors"] == pair["trading_days"]["contributors"]
    assert len(pair["days"]["contributors"]) == 2
    assert abs(pair["days"]["excluding_three"]) < D("1e-20")
    adj = effects.adjusted(base, trial, market.levels)
    assert adj[1] == 1
    assert pair["residuals"]["csi300"]["relative"] == prod(adj)-1
    with pytest.raises(ValueError, match="early cash"):
        effects.paired(base, trial, {}, 2)
    with pytest.raises(ValueError, match="unaligned"):
        effects.paired(base, replace(trial, dates=trial.dates[1:]), {}, 0)
    with pytest.raises(ValueError, match="wealth"):
        effects.concentration([DAYS[0]], [D(0)])


def test_opening_positions_must_reconcile_and_zero_fills_are_not_wins():
    points = [SimpleNamespace(
        total_equity=D(100), cash=D(100), market_value=D(0), trade_date=d,
    ) for d in DAYS[:2]]
    result = SimpleNamespace(equity_curve=points, initial_cash=D(100), positions=[], trades=[])
    assert effects.ledger(result).equity == (100, 100)
    points[1].market_value = D(1)
    with pytest.raises(ValueError, match="unreconciled"):
        effects.ledger(result)
    blocked = {k: dict(blocked="no fills") for k in study.gates.SCENARIOS}
    block = dict(entries={"sync": dict(scenarios=blocked)}, paired={"deferred_vs_sync": blocked})
    report = study.aggregate([block])
    assert report["paired"]["deferred_vs_sync"]["stored"]["relative"]["blocked"] == 1
    assert report["entries"]["sync"]["adjacent"]["total"]["median"] is None
    with pytest.raises(ValueError, match="unexpected rotation sample"):
        study.run("tuned")


def test_equal_endpoints_are_not_a_win_after_compounding_rounded_ratios():
    weights = [D(0)]+[D(".5")]*20
    base = sample([100, 93]+[100]*19, weights, [])
    trial = sample([100, 90]+[100]*19, weights, [])
    market = SimpleNamespace(days=base.dates, levels=[D(1)]*21)
    row = effects.paired(base, trial, {"stock_mean": market}, 0)
    assert row["relative"] == row["complete_relative"] == 0
    assert row["cycles"]["contributors"] == []
    assert row["trading_days"]["excluding_three"] == 0
    assert row["residuals"]["stock_mean"]["relative"] == 0
