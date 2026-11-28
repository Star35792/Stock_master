from datetime import date, timedelta
from decimal import Decimal as D
from itertools import product
from types import SimpleNamespace

import pytest

from scripts.research.challenge_conditional_fill_paths import Account, Holding, Plan, Tape, _advance
from scripts.research.challenge_conditional_portfolio_drawdown import Position, price_step
from scripts.research.challenge_stock_drawdown_path import (
    ExitPosition,
    drawdown_bound,
    replay_deadlines,
)


def test_path_bound_covers_discrete_intraday_extremes_and_gross_cash_after_sale() -> None:
    legs = (ExitPosition(Position("600015.SH", 100, D("0.03")), 1),
            ExitPosition(Position("601333.SH", 100, D("0.07")), 2))
    cash, historical_peak, all_fees = D("45"), D("56"), D("0.63")
    close_bound = drawdown_bound(legs, cash=cash, prior_peak=historical_peak,
                                 total_debit=all_fees, intraday=False).ceiling
    intraday_bound = drawdown_bound(legs, cash=cash, prior_peak=historical_peak,
                                    total_debit=all_fees, intraday=True).ceiling

    def next_prices(leg: ExitPosition, value: D) -> tuple[D, ...]:
        low = price_step(leg.position.symbol, value, rising=False)
        high = price_step(leg.position.symbol, value, rising=True)
        return tuple(D(p).scaleb(-2) for p in range(int(low * 100), int(high * 100) + 1))

    prices_first = next_prices(legs[0], legs[0].position.close)
    prices_second = next_prices(legs[1], legs[1].position.close)
    for first, first_close, second, second_close in product(
        prices_first, prices_first, prices_second, prices_second,
    ):
        second_prices_day_two = next_prices(legs[1], second_close)
        day_one_close = cash + (first_close + second_close) * 100 - D("0.30")
        intraday_peak = max(historical_peak, cash + (first + second) * 100, day_one_close)
        for mark, closing in product(second_prices_day_two, repeat=2):
            day_two_close = cash + (first_close + closing) * 100 - all_fees
            peak = max(historical_peak, day_one_close)
            assert max(1 - day_one_close / historical_peak, 1 - day_two_close / peak) <= close_bound
            gross_mark = cash + (first_close + mark) * 100 - D("0.30")
            peak = max(intraday_peak, gross_mark)
            assert max(1 - day_one_close / intraday_peak, 1 - gross_mark / peak,
                       1 - day_two_close / peak) <= intraday_bound


@pytest.mark.parametrize(("price", "order_quantity"), [(D("3.10"), 1600), (D("49.90"), 100)])
def test_replay_deadlines_match_a_last_day_buy_and_thirty_refusals_per_stock(
    price: D, order_quantity: int,
) -> None:
    first, second = "600015.SH", "601333.SH"
    start = date(2026, 11, 30)
    days = tuple(start + timedelta(days=index) for index in range(66))
    flat = SimpleNamespace(open=price, high=price, low=price, close=price,
                           limit_down=price_step(first, price, rising=False),
                           limit_up=price_step(first, price, rising=True), is_suspended=False,
                           special_treatment_status="normal", volume=100)
    tape = Tape(start - timedelta(days=1), days,
                {(symbol, day): flat for symbol in (first, second)
                 for day in (start - timedelta(days=1), *days)})
    state = Account(cash=D("99684.99"), holdings=(Holding(first, 100, -1),))
    plans = (Plan(second, price),)
    fills = []
    sales = {first: [], second: []}
    for index in range(len(days)):
        branches = list(_advance(tape, plans, state, index, None))
        state = branches[-1] if index + 1 in (3, 35, 66) else branches[0]
        if state.attempts and state.attempts[-1].day == days[index]:
            latest = state.attempts[-1]
            if latest.order.side == "buy":
                assert latest.order.shares == order_quantity
            if latest.fill_quantity:
                fills.append((latest.order.symbol, index + 1))
            if latest.order.side == "sell":
                sales[latest.order.symbol].append(index + 1)
    assert replay_deadlines(30) == (35, 66)
    assert replay_deadlines(30, missed_handover_opens=1) == (35, 67)
    assert fills == [(second, 3), (first, 35), (second, 66)]
    assert sales == {first: list(range(5, 36)), second: list(range(36, 67))}
    assert not state.holdings and state.pending is None
