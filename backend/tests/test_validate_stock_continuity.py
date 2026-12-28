from datetime import date, timedelta
from decimal import Decimal

import duckdb
import pytest

from app.backtest import TargetWeightSignal
from scripts.research import validate_stock_continuity as study
from scripts.research.continuous_stock_replay import FEE_RATES, StockWindow, validate_windows
from scripts.research.dynamic_stock_universe import SelectionPath

D = Decimal
DAYS = [date(2020, 1, 1) + timedelta(days=i) for i in range(1610)]
CONFIG = dict(
    top_n=20, signal_lag=1, rebalance_interval=20, factor_specs=[], lot_size=100,
    portfolio_constraints={}, fee_model_version="a_share_cost_v1", **dict.fromkeys(FEE_RATES, "0"),
)


def windows(days):
    spans = [days[i:i+60] for i in range(0, len(days), 60)]
    return [StockWindow(CONFIG, span, span[::20], [], []) for span in spans]


def basket(i=0):
    return {f"{s:06d}.SH": D(".05") for s in range(i, i+20)}


def test_regular_calendar_extends_the_short_bridge_without_implicit_rebalance():
    previous = windows(DAYS[:1370])
    anchored = previous + windows(DAYS[1370:])
    regular = study.join_windows(previous, windows(DAYS[1380:]), DAYS[1370:1380])
    for grid in (anchored, regular):
        validate_windows(grid, DAYS)
        assert len(grid) == 27 and sum(len(w.dates) for w in grid) == 81
    assert [d for w in regular for d in w.dates] == DAYS[::20]
    assert [w.days[0] for w in regular] == DAYS[::60]
    assert anchored[-4].dates[0] == DAYS[1370] and regular[-4].dates[0] == DAYS[1380]
    assert len(previous[-1].days) == 50
    with pytest.raises(ValueError, match="short block"):
        study.join_windows(previous, [], DAYS[1370:1379])


def test_reconstruct_global_exits_without_losing_old_targets_or_mutating_local_selections():
    grid = windows(DAYS[:20]) + windows(DAYS[20:40])
    targets = {DAYS[0]: basket(), DAYS[20]: basket(10)}
    combined = study.continuous_path(targets, grid)
    assert study.positive_baskets(combined) == targets
    exits = [s for s in combined.signals if s.target_weight == 0]
    assert all(s.signal_date == DAYS[20] for s in exits)
    assert [s.symbol for s in exits] == sorted(set(basket()) - set(basket(10)))
    repeated = TargetWeightSignal(DAYS[20], exits[0].symbol, D("0.05"))
    with pytest.raises(ValueError, match="duplicate"):
        study.positive_baskets(SelectionPath(signals=[exits[0], repeated]))
    with pytest.raises(ValueError, match="calendar"):
        study.continuous_path({DAYS[0]: basket()}, grid)
    targets[DAYS[0]].update({"000000.SH": D("0.04"), "000001.SH": D("0.06")})
    with pytest.raises(ValueError, match="budget"):
        study.continuous_path(targets, grid)


def test_contract_records_all_venue_baseline_and_only_scales_the_budget_variant():
    a = study.account_contract("regular_baseline")
    assert a["target_suffixes"] is None and a["calendar"] == "regular"
    assert a["v2_seats"] == 20 and a["rejection_multiplier"] == D(".3")
    b = study.account_contract("style")
    assert b["target_suffixes"] == (".SH", ".SZ") and b["calendar"] == "anchored"
    assert b["long_seats"] == b["v2_seats"] == 10
    assert study.account_contract("style75") == {**b, "target_budget": D("0.75")}
    assert study.account_contract("split")["style_spread_above"] is None
    assert study.account_contract("style_low")["style_spread_above"] == D("0.025")
    assert study.account_contract("style_high")["style_spread_above"] == D("0.075")
    with pytest.raises(ValueError, match="invalid accounts"):
        study.run(["style", "style"])


@pytest.mark.parametrize("duplicate", [False, True])
def test_compact_sample_rejects_a_lost_capacity_key(duplicate):
    with duckdb.connect() as con:
        con.execute("""
            CREATE TEMP TABLE panel AS
            SELECT 'A' AS symbol, DATE '2020-05-12' AS trade_date, 0.10 AS ret_1d;
            CREATE TEMP TABLE label_bars AS
            SELECT 'B' AS symbol, DATE '2020-05-12' AS trade_date, 10.00 AS amount;
        """)
        if duplicate:
            con.execute("""
                INSERT INTO panel SELECT 'B', trade_date, ret_1d FROM panel;
                INSERT INTO label_bars FROM label_bars;
            """)
        with pytest.raises(ValueError, match="incomplete full-market"):
            study.preserve_panel(con, 0, study.ref.PERIODS["early"])
