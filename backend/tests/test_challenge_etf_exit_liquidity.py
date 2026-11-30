from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from app.backtest import build_fee_model
from app.backtest.tradability import AShareTradabilityPolicy
from scripts.research.challenge_etf_exit_liquidity import (
    DOWN,
    ETF_TICK,
    RETAINED,
    UP,
    HeldState,
    classify_open,
    fresh_witness,
    rounded,
    shortest_breach,
)


def test_outer_bound_contains_exhaustive_grid_even_with_outward_rounding():
    price = Decimal("0.010")
    state = HeldState(price, 1000, Decimal(5), Decimal(15))
    possible = {(price, state.previous_peak)}
    observed_minimum = None
    for days in range(12):
        if any(state.wealth_at(p) < RETAINED * peak for p, peak in possible):
            observed_minimum = days
            break
        next_states = set()
        for previous, peak in possible:
            price = rounded(previous, DOWN)
            while price <= rounded(previous, UP):
                next_states.add((price, max(peak, state.wealth_at(price))))
                price += ETF_TICK
        possible = next_states

    lower, path = shortest_breach(state)
    assert lower is not None and observed_minimum is not None and path is not None
    assert lower <= observed_minimum <= path.rises + path.falls
    assert rounded(Decimal("4.018"), UP) == Decimal("4.420")


def test_latest_case_is_exact_and_reproduces_every_refusal_in_execution():
    replay = fresh_witness(Decimal("4.018"))
    path = replay["verified_path"]

    assert replay["minimum_lower_bound"] == path["blocked_opens"] == 32
    assert path["rises"] == 20 and path["falls"] == 12
    assert path["terminal_price"] == Decimal("14.877")
    assert path["drawdown"] > Decimal("0.30")


def test_price_gate_distinguishes_opening_limit_slippage_and_missing_evidence():
    policy = AShareTradabilityPolicy()
    fees = build_fee_model(fee_model_version="a_share_cost_v1", slippage_bps=Decimal(15))
    bar = SimpleNamespace(is_suspended=False, limit_down=Decimal("3.600"), limit_up=Decimal("4.4"),
                          open=Decimal("3.600"), security_type="etf", trade_date=date(2025, 1, 2))

    assert classify_open(bar, policy, fees) == "opening_at_lower_limit"
    bar.open = Decimal("3.603")
    assert classify_open(bar, policy, fees) == "sell_slippage_outside_band"
    bar.limit_down = None
    assert classify_open(bar, policy, fees) == "unknown_price_band"
