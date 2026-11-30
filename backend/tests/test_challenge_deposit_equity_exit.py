from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from scripts.research.challenge_deposit_benchmark import load_rates
from scripts.research.challenge_deposit_equity_exit import (
    DEPOSIT_PRINCIPAL,
    both_books,
    check_prefix,
    counterexamples,
    first_exit,
    synthetic_market,
)


def test_entry_cap_uses_fixed_lots_and_cash_before_the_first_open():
    market = synthetic_market(24, 20, blocked_opens=False)
    first, _, trigger = both_books(market, 0, 0, 15, [DEPOSIT_PRINCIPAL], [DEPOSIT_PRINCIPAL])
    order = first.frozen_opening_orders[0]

    assert trigger is None and not first.trades
    assert order.quantity_delta == 1300
    assert order.buy_price_ceiling == Decimal("4.419")
    assert order.reserved_cash == Decimal("5758.31705")


def test_exit_at_the_limit_and_result_prefix_survive_a_delayed_open():
    market = synthetic_market(24, 20, blocked_opens=False)
    bank = [DEPOSIT_PRINCIPAL] * len(market.days)
    _, active, trigger = both_books(market, 0, len(bank) - 1, 50, bank, bank, sell_delay=3)
    assert trigger == market.days[8]
    sell = active.frozen_opening_orders[1]
    assert sell.quantity_delta == -1300
    assert sell.execution_date == market.days[9]
    assert [event.trade_date for event in active.execution_events] == market.days[9:12]
    assert active.trades[-1].trade_date == market.days[12]
    check_prefix(market, load_rates(), 0, 8, 14)


def test_first_exit_treats_exactly_thirty_percent_as_triggered():
    dates = [date(2026, 1, 1), date(2026, 1, 2)]
    points = [SimpleNamespace(trade_date=day, cash=Decimal(10000), market_value=Decimal(100),
                              total_equity=Decimal(10100), dividend_receivable=Decimal(0))
              for day in dates]
    bank = [Decimal(60001), Decimal(60000)]
    assert first_exit(SimpleNamespace(equity_curve=points), bank, bank) == dates[-1]


def test_a_positive_etf_price_can_breach_limit_if_sales_are_never_available():
    cases = counterexamples()
    refused = cases["24_up_20_down_open_blocked"]
    available = cases["24_up_20_down_open_delay_0"]

    assert refused["trigger"] == available["trigger"]
    assert refused["terminal_etf"] == Decimal("4.811")
    assert refused["blocked_count"] == 37
    assert refused["exit_fill"] is None and refused["holding_at_end"]
    assert available["exit_fill"] is not None and not available["holding_at_end"]
    assert available["max_drawdown"] < Decimal("0.30") < refused["max_drawdown"]
