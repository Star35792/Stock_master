from collections import Counter
from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from app.backtest.engine import BacktestTrade, EquitySnapshot
from scripts.research import compare_small_stock_etf as trial

STOCK = "600000.SH"


def quote(costs, d, side, px=D("10.00"), qty=1000):
    return costs.apply(
        quantity=qty, reference_price=px, side=side, symbol=STOCK,
        security_type="stock", trade_date=d,
    )


@pytest.mark.parametrize("mode, impact", [("base", 15), ("stress", 50), ("stored", 15)])
def test_cash_debit_matches_opening_notional_and_tax_boundaries(mode, impact):
    costs = trial.OpeningCosts(mode)
    trades = []
    for d in (date(2022, 4, 28), date(2022, 4, 29), date(2023, 8, 25), date(2023, 8, 28)):
        for side in ("buy", "sell"):
            q = quote(costs, d, side)
            assert q.fill_price == D("10.00") and q.impact == impact
            assert q.commission == 5 and not q.slippage_cost
            expected_stamp = 10 if d < date(2023, 8, 28) else 5
            assert q.stamp_duty == (expected_stamp if side == "sell" else 0)
            assert q.transfer_fee == (D(".2") if d < date(2022, 4, 29) else D(".1"))
            trades.append(BacktestTrade(
                d-timedelta(days=1), d, STOCK, side, 1000, D(10), D(10), q.total_fee, D(20000),
            ))
    result = trial.expenses(trades, costs)
    assert result["impact"] == 8*impact
    assert result["fees"] == (D("81.22") if mode == "stress" else D(76))
    assert result["friction"] == result["fees"]+result["impact"]
    with pytest.raises(ValueError, match="tick"):
        quote(costs, date(2023, 8, 28), "buy", D("10.001"))


def test_stock_charge_reserved_at_limit_covers_next_open():
    costs = trial.OpeningCosts("stress")
    first = date(2023, 8, 25)
    for qty in (100, 1000, 5000):
        reserved = qty*D("11.00")+quote(costs, first, "buy", D(11), qty).total_fee
        for i in range(900, 1101):
            px = D(i)/100
            assert qty*px+quote(costs, date(2023, 8, 28), "buy", px, qty).total_fee <= reserved


def test_later_trades_never_turn_an_unfilled_prefix_into_a_zero_return():
    days = [trial.m.END-timedelta(days=1), trial.m.END]
    b = trial.locked.Book(trial.OpeningCosts("base"), None)
    b.daily = [EquitySnapshot(d, D(50000), D(), D(50000)) for d in days]
    b.budgets = [(days[0], D(".50"), D(1), D())]
    before = trial.observed(b, days, Counter(), Counter())
    assert before == dict(blocked="no fills", days_before_stop=2, trades_before_stop=0)
    later = days[-1]+timedelta(days=1)
    b.trades.append(BacktestTrade(
        days[-1], later, STOCK, "buy", 1000, D(10), D(10), D("20.10"), D("39979.90"),
    ))
    b.daily.append(EquitySnapshot(later, D("39979.90"), D(10000), D("49979.90")))
    b.orders.append(trial.locked.Instruction(
        days[-1], STOCK, 0, 1000, 1000, D(11), D("11021.61"),
    ))
    assert trial.observed(b, days, Counter(), Counter()) == before
    b.budgets = [(days[0], D(), D(1), D()), (later, D(".50"), D(1), D())]
    flat = trial.observed(b, days, Counter(), Counter())
    assert flat["total"] == flat["drawdown"] == 0
    assert flat["flat_days"] == 2 and flat["orders"] == 0
    assert flat["month_ends"][-1] == 50000


def test_account_with_no_fills_all_the_way_through_uses_same_prefix_result():
    days = [trial.m.END-timedelta(days=1), trial.m.END, trial.m.END+timedelta(days=1)]
    output = {}
    state = trial.Matched("base", name="half_open", output=output)
    state.book.daily = [EquitySnapshot(d, D(50000), D(), D(50000)) for d in days]
    state.book.budgets = [(days[0], D(".50"), D(1), D())]
    state.boundaries = [{} for _ in trial.low.study.PERIODS]
    row = state.summary(days, days[:1], [2])
    assert row["blocked"] == "no fills"
    assert output[days[0], "base", "half_open"] == dict(
        blocked="no fills", days_before_stop=2, trades_before_stop=0,
    )
