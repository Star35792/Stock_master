from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from scripts.research import compare_stock_reset_windows as reset

D = Decimal
DAYS = [date(2023, 1, 1) + timedelta(days=i) for i in range(360)]
CASH = reset.replay.CAPITAL


def test_every_reset_recreates_own_exits_and_rejects_unexpected_dates():
    grid = [SimpleNamespace(dates=DAYS[i:i+60:20]) for i in range(0, len(DAYS), 60)]
    baskets = {
        day: {f"{i:06d}.SH": D("0.05") for i in range(start, start+20)}
        for start, day in enumerate(DAYS[::20])
    }
    paths = reset.reset_targets(baskets, grid)
    assert len(paths) == 6
    for w, orders in zip(grid, paths, strict=True):
        opening = [s for s in orders if s.signal_date == w.dates[0]]
        assert len(opening) == 20 and all(s.target_weight == D("0.05") for s in opening)
        assert [s.signal_date for s in orders if not s.target_weight] == w.dates[1:]
    with pytest.raises(ValueError, match="calendar"):
        reset.reset_targets(baskets, grid[:-1])
    with pytest.raises(ValueError, match="calendar"):
        reset.reset_targets(baskets, grid[::-1])


def test_paired_reset_matches_exposure_only_by_secondary_gate_even_on_switches():
    fits = [
        dict(
            test=[DAYS[i], DAYS[i+59]],
            secondary=dict(
                train=[DAYS[i]-timedelta(days=170), DAYS[i]-timedelta(days=1)],
                gate="pass" if i == 0 else "exit",
            ),
            decisions=[dict(day=d, style={"switch": True}) for d in DAYS[i:i+60:20]],
        )
        for i in (0, 60)
    ]
    local = {
        key: {
            d: {f"{j+30*k:06d}.SH": D(".015") if not k and d >= DAYS[60] else D(".05")
                for j in range(20)}
            for d in DAYS[:120:20]
        }
        for k, key in enumerate(("baseline", "style", "split"))
    }
    actual = reset.matched_budgets(local, fits)
    for name, key in reset.BUDGET_PAIRS.items():
        for d, basket in actual[name].items():
            assert list(basket) == list(local[key][d])
            assert sum(basket.values()) == (D(".3") if d >= DAYS[60] and key != "baseline" else 1)
    assert sum(local["style"][DAYS[60]].values()) == 1
    assert sum(local["baseline"][DAYS[60]].values()) == D(".3")
    with pytest.raises(ValueError, match="unpaired"):
        reset.matched_budgets(local, fits[:1])
    with pytest.raises(ValueError, match="ambiguous"):
        reset.matched_budgets(local, fits+fits)
    local["baseline"][DAYS[60]]["000000.SH"] = D(".05")
    with pytest.raises(ValueError, match="weights"):
        reset.matched_budgets(local, fits)
    fits[1]["secondary"]["train"][1] = DAYS[60]
    with pytest.raises(ValueError, match="unavailable"):
        reset.matched_budgets(local, fits)


def accounts(*, cash_only=False):
    results = []
    for i in range(6):
        dates = DAYS[i*60:(i+1)*60]
        curve = [
            SimpleNamespace(
                trade_date=d, market_value=D(0),
                total_equity=CASH * (2 if i == 0 and d > dates[0] and not cash_only else 1),
            )
            for d in dates
        ]
        trade = SimpleNamespace(
            trade_date=dates[1], commission=D("5"), quantity=100, fill_price=D("100"),
        )
        results.append(SimpleNamespace(
            initial_cash=CASH, equity_curve=curve, trades=[] if cash_only else [trade],
            execution_events=[],
        ))
    return results


def test_reset_turnover_uses_unscaled_capital_for_every_window():
    summary = reset.stitch(accounts(), DAYS, summary=False)
    assert summary["two_sided_turnover"] == D(60000) / (CASH * 419 / 360)
    assert summary["periods"] == [1, 0, 0, 0, 0, 0]
    assert summary["total"] == 1 and summary["trades"] == 6
    assert summary["daily_equity"][-1] == CASH * 2
    assert "daily_equity" not in reset.stitch(accounts(), DAYS, summary=True)
    blocked = reset.stitch(accounts(cash_only=True), DAYS, summary=True)
    assert blocked["trades"] == 0 and blocked["blocked"] == "no fills" and "total" not in blocked


@pytest.mark.parametrize("change", ["equity", "holdings", "initial", "early_fill", "short"])
def test_rebasing_cannot_hide_first_day_exposure_or_a_different_contract(change):
    rows = accounts()
    last = rows[-1]
    if change == "equity":
        last.equity_curve[0].total_equity *= D(".95")
    elif change == "holdings":
        last.equity_curve[0].market_value = D(5000)
    elif change == "initial":
        last.initial_cash = D(950000)
    elif change == "early_fill":
        last.trades[0].trade_date = last.equity_curve[0].trade_date
    else:
        last.equity_curve.pop()
    with pytest.raises(ValueError, match="starting capital" if change == "initial" else "reset"):
        reset.stitch(rows, DAYS, summary=True)


def archive():
    rows = {
        k: {"equity_sha256": h, "trades": n} for k, (h, n) in reset.ARCHIVE_CURVES.items()
    }
    return dict(**reset.ARCHIVE_INPUTS, reference=rows.pop("reference"), accounts={"dynamic": rows})


@pytest.mark.parametrize("key", list(reset.ARCHIVE_CURVES))
def test_archive_cannot_match_only_the_visible_prefix_or_skip_fills(key):
    report = archive()
    reset.verify_archive(report)
    row = report["reference"] if key == "reference" else report["accounts"]["dynamic"][key]
    row["trades"] -= 1
    with pytest.raises(ValueError, match="fills"):
        reset.verify_archive(report)
    row["trades"] += 1
    digest = row["equity_sha256"]
    assert len(digest) == 64
    row["equity_sha256"] = digest[:16] + "0" * 48
    with pytest.raises(ValueError, match="equity"):
        reset.verify_archive(report)


@pytest.mark.parametrize("key", list(reset.ARCHIVE_INPUTS))
def test_hidden_change_of_release_calendar_or_factor_evidence_is_blocked(key):
    with pytest.raises(ValueError, match="inputs"):
        reset.verify_archive({**archive(), key: "0" * 64})
