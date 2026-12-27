from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import duckdb
import pytest

from app.backtest import (
    BacktestResult,
    BacktestTrade,
    EquitySnapshot,
    PositionSnapshot,
    TargetWeightSignal,
)
from app.backtest.stock_scenario import ExDateEvent
from scripts.research import (
    compare_stock_candidate_risk as risk,
    stock_drawdown_attribution as attr,
)
from scripts.research.dynamic_stock_universe import SelectionPath

D = Decimal
DAYS = [date(2025, 1, 2) + timedelta(days=i) for i in range(6)]


def point(i, cash, market="0"):
    return EquitySnapshot(DAYS[i], D(cash), D(market), D(cash) + D(market))


def example():
    trades = [
        BacktestTrade(DAYS[0], DAYS[1], "A", "buy", 10, D(10), D("10.1"), D(1), D(898)),
        BacktestTrade(DAYS[1], DAYS[2], "A", "sell", 12, D(9), D("8.9"), D(1), D("1003.8")),
        BacktestTrade(DAYS[1], DAYS[2], "B", "buy", 10, D(10), D("10.1"), D(1), D("901.8")),
        BacktestTrade(DAYS[2], DAYS[3], "B", "sell", 10, D(8), D("7.9"), D(1), D("980.79")),
    ]
    positions = [
        PositionSnapshot(DAYS[1], "A", 10, D(12), D(120)),
        PositionSnapshot(DAYS[2], "B", 10, D(8), D(80)),
    ]
    points = [point(0, 1000), point(1, 898, 120), point(2, "902.79", 80), point(3, "980.79")]
    result = BacktestResult(D(1000), D("980.79"), D("-.01921"), trades, positions, points)
    inputs = SimpleNamespace(
        events={
            DAYS[2]: {
                "A": ExDateEvent(D(".1235"), D(".2"), "mixed"),
                "B": ExDateEvent(D(1), D(), "cash_dividend"),
            }
        },
        industries={DAYS[2]: {"A": "X", "B": "Y"}, DAYS[3]: {"B": "Z"}},
    )
    return result, inputs


def test_session_exposure_keeps_dividends_and_bonus_shares_with_prior_holders():
    result, inputs = example()
    inputs.quotes = {
        ("A", DAYS[1]): SimpleNamespace(open=D(10), close=D(12)),
        ("A", DAYS[2]): SimpleNamespace(open=D(9), close=D(10)),
        ("B", DAYS[2]): SimpleNamespace(open=D(10), close=D(8)),
        ("B", DAYS[3]): SimpleNamespace(open=D(8), close=D(7)),
    }
    inputs.suspended_days = set()
    inputs.marks = {}
    legs = attr.attribution(result, inputs, D(".2"), include_legs=True)["legs"]
    assert legs[0].prior_value == legs[0].invested_open == 0
    assert legs[1].prior_value == 0 and legs[1].intraday_pnl == 20
    assert legs[2].prior_value == 120 and legs[2].overnight_pnl == D("-11.01")
    assert legs[2].invested_open == 100 and legs[2].intraday_pnl == -20
    assert legs[2].fees == 2 and legs[2].slippage == D("2.2")
    assert legs[3].prior_value == 80 and legs[3].invested_open == 0
    inputs.quotes["A", DAYS[2]].open = D("8.9")
    with pytest.raises(ValueError, match="opening quote"):
        attr.attribution(result, inputs, D(".2"), include_legs=True)


def test_ex_day_liquidation_new_purchases_fees_and_reference_interval():
    result, inputs = example()
    report = attr.attribution(result, inputs, D(".2"), (DAYS[0], DAYS[2]))
    own = report["own"]
    assert (own["start"], own["end"], own["recovered_on"]) == (DAYS[1], DAYS[3], None)
    assert own["net_pnl"] == D("-37.21")
    assert own["net_return"] == D("980.79") / 1018 - 1
    assert own["net_dividends"] == D(".99")
    assert (own["fees"], own["slippage"]) == (3, D("3.2"))
    assert own["gross_before_costs_and_dividends"] == -32
    assert [(v["key"], v["pnl"]) for v in own["symbols"]["worst"]] == [
        ("B", -24),
        ("A", D("-13.21")),
    ]
    assert own["symbols"]["other_net"] == 0 and own["industries"]["count"] == 3
    assert report["reference"]["net_return"] == D("982.79") / 1000 - 1
    assert report["matched_days"] == 4


def test_summary_distinguishes_own_and_common_loss_and_keeps_rejections():
    result, inputs = example()
    analysis = attr.attribution(result, inputs, D(".2"), (DAYS[0], DAYS[2]))
    report = dict(
        total=result.total_return,
        drawdown=analysis["own"]["net_return"],
        sharpe=None,
        average_exposure=None,
        two_sided_turnover=None,
        equity_sha256="example",
        attribution=analysis,
        unknown_status=dict(targets=0, details=[]),
    )
    live = dict(accepted=1, reports=dict(adjacent=report))
    blocked = dict(accepted=0, reports=dict(adjacent=dict(blocked="no_accepted_windows")))
    rows = risk.compact(
        dict(reduced=1, accounts=dict(candidate=live, fixed75=live, retain=blocked))
    )
    assert rows["reduced"] == 1
    accounts = rows["accounts"]
    assert accounts["retain"]["adjacent"] == {"blocked": "no_accepted_windows"}
    assert accounts["candidate"]["adjacent"]["candidate_interval_return"] == report["drawdown"]
    trial = accounts["fixed75"]["adjacent"]
    assert trial["unknown_status"] == {"targets": 0}
    assert trial["candidate_interval_return"] == analysis["reference"]["net_return"]
    assert trial["risk_window"]["start"] == DAYS[1]
    assert trial["risk_window"]["worst_stock"]["key"] == "B"


def test_latest_equal_peak_first_deepest_trough_and_first_recovery():
    points = [point(i, x) for i, x in enumerate([10, 10, 8, 8, 10, 12])]
    assert attr.worst_interval(points) == ((DAYS[1], DAYS[2]), DAYS[4])
    assert attr.worst_interval(points[:2]) is None
    assert attr.worst_interval([point(0, 1), point(1, 2)]) is None
    with pytest.raises(ValueError, match="positive"):
        attr.worst_interval([point(0, 0)])


@pytest.mark.parametrize(
    "field", ["quantity", "price", "cash", "equity", "duplicate", "fee", "tail"]
)
def test_unreconciled_ledger_never_produces_contributions(field):
    result, inputs = example()
    if field == "quantity":
        result.positions[0] = replace(result.positions[0], quantity=12, close=D(10))
    elif field == "price":
        result.positions[0] = replace(result.positions[0], close=D(10))
    elif field == "cash":
        result.equity_curve[-1] = replace(result.equity_curve[-1], cash=D(999))
    elif field == "equity":
        result.equity_curve[-1] = replace(result.equity_curve[-1], total_equity=D(999))
    elif field == "duplicate":
        result.positions.append(result.positions[0])
    elif field == "fee":
        result.trades[1] = replace(result.trades[1], commission=D(2))
    else:
        result.trades.append(replace(result.trades[0], trade_date=DAYS[4]))
    with pytest.raises(ValueError):
        attr.attribution(result, inputs, D(".2"))


def test_no_drawdown_and_flat_held_mark_before_a_delayed_sale():
    result, inputs = example()
    points = result.equity_curve
    points.insert(3, point(3, "902.79", 80))
    points[-1] = point(4, "980.79")
    result.positions.append(replace(result.positions[-1], trade_date=DAYS[3]))
    result.trades[-1] = replace(result.trades[-1], trade_date=DAYS[4])
    report = attr.attribution(result, inputs, D(".2"), (DAYS[2], DAYS[3]))
    assert report["reference"]["net_pnl"] == 0
    assert report["own"]["end"] == DAYS[4]
    assert report["own"]["net_pnl"] == D("-37.21")
    empty = BacktestResult(D(1), D(1), D(), [], [], [point(0, 1), point(1, 1)])
    assert attr.attribution(empty, inputs, D())["own"] is None
    with pytest.raises(ValueError, match="interval"):
        attr.attribution(empty, inputs, D(), (DAYS[0], DAYS[2]))


def test_market_breadth_excludes_only_missing_history_and_respects_ties():
    with duckdb.connect() as con:
        con.execute(
            """
            CREATE TABLE panel AS SELECT day AS trade_date, v AS momentum_60
            FROM (VALUES (?,1),(?,0),(?,NULL),(?,0),(?,1),(?,-1),(?,NULL)) t(day,v)
        """,
            [DAYS[0]] * 3 + [DAYS[1]] * 3 + [DAYS[2]],
        )
        observed = risk.signal_breadth(con, DAYS[:2])
        assert observed[DAYS[0]] == dict(positive=1, observed=2, budget=1)
        assert observed[DAYS[1]] == dict(positive=1, observed=3, budget=D(".5"))
        with pytest.raises(ValueError, match="invalid breadth"):
            risk.signal_breadth(con, DAYS[:3])
        with pytest.raises(ValueError, match="missing breadth"):
            risk.signal_breadth(con, [DAYS[4]])
        con.execute("DELETE FROM panel WHERE trade_date>?", [DAYS[0]])
        assert risk.signal_breadth(con, DAYS[:1]) == {DAYS[0]: observed[DAYS[0]]}


def test_budgets_cannot_change_selection_or_erase_exits_even_on_rejected_dates():
    original = SelectionPath(
        rank_buffer=True,
        signals=[
            TargetWeightSignal(DAYS[0], "A", D(".05")),
            TargetWeightSignal(DAYS[1], "A", D(".05")),
            TargetWeightSignal(DAYS[2], "A", D(0)),
        ],
    )
    scaled = risk.scaled_path(original, {DAYS[0]: dict(budget=1), DAYS[1]: dict(budget=D(".5"))})
    static = risk.scaled_path(original, {}, D(".75"))
    assert scaled.rank_buffer
    assert [s.target_weight for s in scaled.signals] == [D(".05"), D(".025"), 0]
    assert [s.target_weight for s in static.signals] == [D(".0375"), D(".0375"), 0]
    assert scaled.signals[-1] == static.signals[-1] == original.signals[-1]
    assert original.signals[1].target_weight == D(".05")


def test_all_rejected_period_reports_each_block_without_breadth_or_replay(monkeypatch):
    window = SimpleNamespace(config=dict.fromkeys(risk.portfolios.FEE_RATES, "0.01"))

    def rejected(*args):
        return {
            k: (SelectionPath(rank_buffer=spec.buffer), [window], [{"gate": "exit"}])
            for k, spec in risk.RANKINGS.items()
        }

    monkeypatch.setattr(risk.portfolios, "make_paths", rejected)
    paths, dates = risk.risk_paths(None, [], {}, [], {})
    assert dates == {}
    assert paths.keys() == risk.RANKINGS.keys() | risk.BUDGETS.keys()
    accounts = {}
    for k, (path, windows, decisions) in paths.items():
        reports = risk.portfolios.evaluate(None, path, windows, attribution_windows={})
        assert all(
            v["blocked"] == "no accepted training windows" and "total" not in v
            for v in reports.values()
        )
        accounts[k] = dict(reports=reports, windows=decisions)
    assert all("blocked" in x["adjacent"] for x in risk.paired_summary(accounts).values())
