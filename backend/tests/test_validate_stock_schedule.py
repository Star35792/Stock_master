from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from scripts.research import validate_stock_schedule as study

D = Decimal
HISTORY = [date(2020, 1, 1) + timedelta(days=i) for i in range(610)]
DAYS = HISTORY[-240:]
CONFIG = dict(signal_lag=1, top_n=20, rebalance_interval=20)


def names(k):
    return tuple(f"{s:06d}.SZ" for s in range(k, k+40))


def ranked(i, *, gate=False, switch=False):
    a, b, c = names(i*3), names(2000+i*3), names(3000+i*3)
    return study.Ranking(a, b, c, b[:20], gate, switch)


def table():
    return {
        (study.anchor(phase, i), i): ranked(i)
        for i in range(len(DAYS)) for phase in (i % 20, 0, 10)
    }


def test_crossed_refit_never_uses_a_future_decision_or_unmatured_endpoint():
    assert study.anchor(10, 0) == -50
    assert study.anchor(10, 9) == -50
    assert study.anchor(10, 10) == 10
    assert study.anchor(0, 70) == 60
    for phase in range(20):
        for i in range(240):
            epoch = study.anchor(phase, i)
            assert epoch <= i < epoch + 60
            assert (epoch - phase) % 60 == 0
    long, short = study.training_slices(HISTORY, -50)
    assert len(long) == 260 and long[0] == HISTORY[60]
    assert len(short) == 120 and short == long[-120:]
    assert short[-1] == long[-1] == HISTORY[-291]
    with pytest.raises(ValueError, match="insufficient"):
        study.training_slices(HISTORY[1:], -50)
    with pytest.raises(ValueError, match="phase"):
        study.anchor(20, 0)


def test_first_basket_replicates_dual_ordering_and_rotates_even_ranks():
    row = ranked(0)
    initial, first_kept = study.choose(row, "split")
    assert initial.keys() == study.dual.combine(row.long, row.short, 10)[0]
    assert first_kept == set(row.long[:10:2] + row.short[:10:2])
    assert study.choose(row, "style")[0] == initial
    other = ranked(0, switch=True)
    fixed, _ = study.choose(other, "style")
    assert fixed.keys() == set(row.fixed[:20])
    selected, kept = study.choose(row, "split", first_kept)
    assert initial == selected and kept.isdisjoint(first_kept)
    assert len(kept) == 10
    assert sum(study.choose(row, "baseline")[0].values()) == D(".30")
    assert sum(study.choose(ranked(0, gate=True), "baseline")[0].values()) == D(1)
    with pytest.raises(ValueError, match="rolling"):
        study.choose(row, "style", set(row.long[:9]))
    with pytest.raises(ValueError, match="distinct"):
        study.choose(study.Ranking((), (), (), (), True, False), "split")


def test_all_signals_use_their_own_training_calendar_and_full_valuation_blocks():
    rows = table()
    trials = list(study.trials())
    assert len(trials) == len({t[0] for t in trials}) == 86
    for key, name, fit_phase, signal_phase, stagger in trials:
        path, windows, kept, epochs = study.phase_paths(
            DAYS, CONFIG, rows, name, fit_phase, signal_phase, stagger=stagger,
        )
        assert [d for w in windows for d in w.days] == DAYS
        dates = [d for w in windows for d in w.dates]
        assert dates == DAYS[signal_phase::(10 if stagger else 20)]
        assert [w.config["rebalance_interval"] for w in windows] == [10 if stagger else 20]*4
        assert [w.days[0] for w in windows] == DAYS[::60]
        baskets = study.study.positive_baskets(path)
        assert sorted(baskets) == dates
        assert all(len(names) == 20 for names in baskets.values())
        if stagger:
            assert len(kept) == 23
            assert all(kept[d] <= baskets[d].keys() & baskets[p].keys()
                       for p, d in zip(dates, dates[1:], strict=False))
        if key == "cross_split_10_0":
            assert epochs[:4] == [-50, 10, 10, 10]
        if key == "baseline_19":
            assert path.signals[-1].signal_date == DAYS[-1]
    assert CONFIG["rebalance_interval"] == 20


def test_last_day_signal_has_no_next_close_and_preserved_names_can_still_trade():
    result = SimpleNamespace(
        equity_curve=[SimpleNamespace(
            trade_date=d, market_value=D(80), total_equity=D(100) if i < 20 else D(110),
        ) for i, d in enumerate(DAYS)],
        execution_events=[],
        trades=[SimpleNamespace(
            symbol="A", signal_date=DAYS[10], quantity=100, fill_price=D("14.1"),
        )],
    )
    row = study.execution_summary(result, DAYS, DAYS[-1], {DAYS[10]: {"A"}})
    assert row["earliest_settlement"] is None and row["last_fills"] == 0
    assert row["retained_fills"] == 1 and row["retained_notional"] == D(1410)
    assert row["post_start_return"] == D(".1")


def test_compare_within_each_offset_including_failed_accounts():
    entries = {}
    for k, name, f, p, stagger in study.trials():
        value = D(p)/100 + (D(".03") if name != "baseline" else D(0))
        if stagger:
            value += D(".02")
        if f == 10 and p == 0:
            value += D(".04")
        row = dict(
            total=value, drawdown=-value, average_exposure=D(".6"), trades=p,
            execution_diagnostics={"post_start_return": value},
        )
        entries[k] = dict(scenarios={"adjacent": row})
    entries["baseline_19"]["scenarios"]["adjacent"] = {"blocked": "no fills"}
    diff = study.comparisons(entries, "style", "adjacent")
    assert diff["total"]["blocked"] == 1 and diff["total"]["positive"] == 19
    assert diff["total"]["median"] == diff["total"]["q1"] == D(".03")
    assert diff["interaction"] == D("-.04")
    assert diff["rotation_vs_offset_0"]["median"] == D(".02")
    assert diff["rotation_vs_offset_10"]["median"] == D("-.08")
    risk = study.absolute_distributions(entries, "baseline", "adjacent")
    assert risk["total"]["valid"] == 19 and risk["average_exposure"]["median"] == D(".6")
    rotation = study.absolute_distributions(entries, "split", "adjacent", rotate=True)
    assert rotation["total"]["valid"] == 10 and rotation["trades"]["median"] == D("4.5")
    assert study.distribution([None, None])["median"] is None
    assert study.distribution([D(4), D(3), None, D(2), D(1)])["q1"] == D("1.5")
