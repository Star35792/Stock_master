from decimal import Decimal

from app.backtest.cash_dividend import ResearchCashDividend
from scripts.research.challenge_deposit_benchmark import load_rates
from scripts.research.challenge_etf_deadline_budget import (
    DEPOSIT_PRINCIPAL,
    DOWN,
    LOSS_LIMIT,
    SYMBOL,
    TRANSIENT_RESERVE,
    UP,
    audit_economic_prices,
    cash_bases,
    check_prefix,
    deadline_ceiling,
    make_price_path,
    opening_state,
    price_path_stress,
    rounded,
    run_candidate,
)


def rising_market(days: int):
    market = make_price_path(Decimal("4.018"), days, 0)
    for bar in market.bars:
        bar.high, bar.low = max(bar.open, bar.close), min(bar.open, bar.close)
    return market


def test_first_buy_is_frozen_at_signal_close_and_default_gate_is_preserved():
    market = rising_market(1)
    bank = [DEPOSIT_PRINCIPAL]
    run, exit_ = run_candidate(market, 0, 0, 15, bank, bank)
    order = run.frozen_opening_orders[0]

    assert exit_ is None and not run.trades
    assert order.quantity_delta == 1300
    assert deadline_ceiling(opening_state(order, market.bars[0].close), 15) < LOSS_LIMIT


def test_transient_amount_signals_at_excess_and_next_open_can_remain_unobserved():
    market = rising_market(1)
    bank = [DEPOSIT_PRINCIPAL, DEPOSIT_PRINCIPAL + TRANSIENT_RESERVE]
    vested = [DEPOSIT_PRINCIPAL] * 2
    _, no_exit = run_candidate(market, 0, 1, 15, bank, vested)
    bank[1] += Decimal("0.01")
    held, exit_ = run_candidate(market, 0, 1, 15, bank, vested)

    assert no_exit is None
    assert exit_ and exit_.reason == "transient_valuation" and exit_.day == market.days[1]
    assert len(held.trades) == 1
    assert held.frozen_opening_orders[-1].execution_date == market.days[2]


def test_thirty_refused_opens_with_transient_loss_pass_but_longer_delay_can_breach():
    paths = price_path_stress(Decimal("4.018"))
    inside, outside = paths[30], paths[35]

    assert inside["refused"] == 30 and inside["exit_fill"]
    assert inside["transient_max"] == TRANSIENT_RESERVE
    assert inside["intraday_drawdown"] < inside["exit"]["prior_bound"] < LOSS_LIMIT
    assert not inside["refusal_budget_breached"]
    assert outside["refusal_budget_breached"] and outside["intraday_drawdown"] > LOSS_LIMIT


def test_extra_market_prices_cannot_change_the_earlier_certificate_or_order():
    market = rising_market(25)
    check_prefix(market, load_rates(), 0, 6, 50)


def test_ex_date_price_band_rejects_a_buy_without_overnight_entitlement():
    market = rising_market(0)
    start, ex = market.days
    payout = Decimal("0.092")
    market.dividends.append(ResearchCashDividend(SYMBOL, start, ex, ex, payout))
    bar = market.bars[1]
    bar.open = bar.high = bar.low = bar.close = market.bars[0].close - payout
    bar.limit_down, bar.limit_up = rounded(bar.open, DOWN), rounded(bar.open, UP)
    funds = [DEPOSIT_PRINCIPAL] * 2
    prefix, _ = run_candidate(market, 0, 0, 15, funds[:1], funds[:1], dividend_aware=True)
    run, signal = run_candidate(market, 0, 1, 15, funds, funds, dividend_aware=True)

    assert prefix.frozen_opening_orders == run.frozen_opening_orders
    assert not run.trades and signal is None
    assert "adjusted opening band" in run.execution_events[0].reason
    assert run.research_dividends[0].net == 0
    assert audit_economic_prices(market) == {"cash_distributions": 1, "economic_prices_checked": 1}


def test_entitled_dividends_on_refusal_or_exit_are_counted_only_once():
    stress = price_path_stress(Decimal("4.018"), dividend_aware=True)
    during = stress["dividend_during_refusals"]
    on_exit = stress["dividend_on_sell_open"]

    for row in (during, on_exit):
        assert row["refused"] == 30 and row["exit_fill"]
        assert row["total_cash_dividend_right"] == Decimal("119.60")
        assert row["intraday_drawdown"] < LOSS_LIMIT
        assert len(row["covered_cash_distributions"]) == 1
        assert not row["unsupported_price_bands"] and not row["protected_cash_decreased"]
    assert during["receivable_after_sale"] == 0
    assert on_exit["receivable_after_sale"] == Decimal("119.60")
    principal = Decimal(90000)
    receivable = Decimal("119.60")
    before_payment = cash_bases(
        Decimal(10000), receivable, principal, principal, dividend_aware=True,
    )
    after_payment = cash_bases(Decimal(10000) + receivable, Decimal(0), principal, principal,
                               dividend_aware=True)
    assert before_payment == after_payment == (Decimal("100119.60"), Decimal(0))
