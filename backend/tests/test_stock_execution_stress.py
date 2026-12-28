from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.backtest import DailyEventBacktestEngine, TargetWeightSignal
from app.backtest.stock_scenario import (
    ExDateEvent,
    StockExecutionStress,
    StockReplayScenario,
    UnsettledStockAction,
)
from app.portfolio import PortfolioConstraints
from scripts.research import replay_dynamic_stock_pool as dynamic

D = Decimal
DAYS = [date(2023, 2, 6)+timedelta(days=n) for n in range(5)]
STAR = "688001.SH"


def action(**changes):
    data = dict(
        action_type="rights_issue", cash_dividend=D(0), bonus_share_ratio=None,
        transfer_share_ratio=None, rights_issue_ratio=D("0.15"), rights_issue_price=D("14.43"),
        split_ratio=None, source_name="market",
    )
    return dynamic.stock_event(SimpleNamespace(**{**data, **changes}))


def mixed():
    return action(
        action_type="mixed", cash_dividend=D("0.060020"), transfer_share_ratio=D("0.20008000"),
        rights_issue_ratio=D(0), rights_issue_price=D(0),
    )


def run_case(
    weights, *, stress=None, event=None, capital="10000", fee="0", symbol=STAR, lower=None,
):
    engine = DailyEventBacktestEngine(
        initial_cash=D(capital), commission_rate=D(fee), slippage_bps=D(0),
        portfolio_constraints=PortfolioConstraints(
            max_symbol_weight=D(1), max_industry_weight=D(1), cash_reserve_rate=D(0),
        ),
    )
    bars = [SimpleNamespace(
        trade_date=d, symbol=symbol, open=D(10), close=D(10), security_type="stock",
        adjust_type="none", is_suspended=False, limit_up=D(11),
        limit_down=D(9 if d != lower else 10),
    ) for d in DAYS]
    return engine.run(
        bars=bars, signals=[TargetWeightSignal(DAYS[i], symbol, D(w)) for i, w in weights],
        execution_calendar={symbol: DAYS},
        stock_scenario=StockReplayScenario(
            {DAYS[2]: {symbol: event}} if event else {}, {d: {symbol: "one"} for d in DAYS},
            tax_rate=D("0.2"), use_plan_quantities=True, stress=stress,
        ),
    )


def test_fractional_grant_is_opt_in_accounts_for_mixed_and_preserves_tax_on_old_shares():
    event = mixed()
    for naive in (None, StockExecutionStress()):
        with pytest.raises(UnsettledStockAction, match="fractional"):
            run_case([(0, "1")], stress=naive, event=event)
    outputs = []
    for mode, extra in (("floor", 200), ("ceil", 201)):
        stress = StockExecutionStress(fractional=mode)
        result = run_case([(0, "1"), (1, "0")], event=event, stress=stress)
        assert [t.quantity for t in result.trades] == [1000, 1000+extra]
        assert result.final_equity-result.trades[-1].cash_after == D("48.02")
        row, = stress.adjustments
        assert row["held"] == 1000 and row["added"] == extra
        assert row["difference"] == extra-D("200.08000000")
        assert row["day"] == DAYS[2] and row["rounding"] == mode
        outputs.append(result)
    assert outputs[0].equity_curve[:2] == outputs[1].equity_curve[:2]
    assert outputs[1].final_equity-outputs[0].final_equity == 10
    # No entitlement on the first buy if the account was flat before the ex date.
    stress = StockExecutionStress(fractional="ceil")
    result = run_case([(1, "1")], event=event, stress=stress)
    assert result.final_equity == 10000 and not stress.adjustments
    for unchecked in (
        replace(event, share_components_checked=False),
        action(
            action_type="mixed", rights_issue_ratio=None,
            bonus_share_ratio=D("0.2"), cash_dividend=D("0.01"),
        ),
        action(
            action_type="bonus_share", rights_issue_ratio=None, rights_issue_price=None,
            bonus_share_ratio=D("0.12345"), source_name=" ",
        ),
    ):
        with pytest.raises(UnsettledStockAction, match="unchecked share"):
            run_case([(0, "1")], event=unchecked, stress=stress)


def test_declined_rights_never_produce_cash_or_stock_and_the_ex_day_has_no_fills():
    event = action()
    with pytest.raises(UnsettledStockAction, match="unsupported"):
        run_case([(0, "1")], event=event)
    stress = StockExecutionStress(decline_rights=True)
    result = run_case([(0, "1"), (1, "0")], event=event, stress=stress)
    assert [(t.quantity, t.trade_date) for t in result.trades] == [(1000, DAYS[1]), (1000, DAYS[3])]
    assert result.final_equity == 10000
    retry, = result.execution_events
    assert retry.next_execution_date == DAYS[3]
    assert retry.reason == "research:declined_rights_ex_date"
    row, = stress.adjustments
    assert row["added"] == row["cash_effect"] == 0
    assert (row["ratio"], row["price"]) == (D("0.15"), D("14.43"))
    empty = StockExecutionStress(decline_rights=True)
    blocked = run_case([(1, "1")], event=event, stress=empty)
    assert not blocked.trades and not empty.adjustments
    assert blocked.execution_events[0].status == "blocked_final"


def test_unknown_or_incomplete_events_still_block_on_actual_exposure():
    for bad in (
        action(action_type="mixed"), action(rights_issue_price=None),
        action(rights_issue_ratio=D("-0.15")), action(source_name=""),
        action(split_ratio=D("2")), action(cash_dividend=D("0.01")),
        action(transfer_share_ratio=D("0.2")), ExDateEvent(D(0), D(0), "unsupported"),
    ):
        with pytest.raises(UnsettledStockAction, match="unsupported"):
            run_case([(0, "1")], event=bad, stress=StockExecutionStress("ceil", True, True))
    scenario = StockReplayScenario(
        {DAYS[0]: {STAR: action()}}, {}, stress=StockExecutionStress(decline_rights=True),
    )
    with pytest.raises(UnsettledStockAction, match="missing ex-date"):
        scenario.apply_at_open(DAYS[0], {STAR: 200}, set())
    with pytest.raises(ValueError, match="stress"):
        StockExecutionStress(fractional="nearest")
    with pytest.raises(ValueError, match="audited"):
        dynamic.replay(None, {}, [], None, stress=StockExecutionStress())


def test_star_minimum_after_cash_clipping_sell_retry_and_full_dust_exit():
    stress = StockExecutionStress(star_minimum=True)
    # Plan says 200 shares. Fees only allow 100 at execution.
    legacy = run_case([(0, "1")], capital="2000", fee="0.01")
    assert legacy.trades[0].quantity == 100
    result = run_case([(0, "1")], capital="2000", fee="0.01", stress=stress)
    assert not result.trades and result.final_equity == 2000
    assert result.execution_events[0].reason == "research:star_minimum_quantity"
    assert run_case([(0, "0.1")], stress=stress, symbol="600001.SH").trades[0].quantity == 100
    weights = [(0, "0.3"), (1, "0.2"), (3, "0")]
    result = run_case(weights, stress=stress, lower=DAYS[2])
    assert [t.quantity for t in result.trades] == [300, 300]
    assert [e.status for e in result.execution_events] == ["retry_scheduled", "blocked_final"]
    assert result.execution_events[-1].trade_date == DAYS[3]
    sold = run_case([(0, "0.3"), (1, "0.1"), (2, "0")], stress=stress)
    assert [t.quantity for t in sold.trades] == [300, 200, 100]
    assert not stress.reject_quantity(STAR, "sell", 199, 199)
    assert stress.reject_quantity(STAR, "sell", 100, 299)
    assert not stress.reject_quantity(STAR, "sell", 200, 299)
    assert stress.reject_quantity("689001.SH", "buy", 199, 299)
    assert not stress.reject_quantity("688001.SZ", "buy", 100, 0)


def test_source_precision_can_even_change_whether_a_distribution_is_integral():
    clipped = mixed()
    precise = replace(clipped, extra_shares=D("0.2000796"), cash_per_share=D("0.0600239"))
    assert clipped.extra_shares*12500 == 2501
    assert precise.extra_shares*12500 == D("2500.995")
    first = run_case([(0, "1")], capital="125000", event=clipped)
    assert first.positions[-1].quantity == 15001
    with pytest.raises(UnsettledStockAction, match="fractional"):
        run_case([(0, "1")], capital="125000", event=precise)
    second = run_case(
        [(0, "1")], capital="125000", event=precise, stress=StockExecutionStress("floor"),
    )
    assert second.positions[-1].quantity == 15000


def test_fewer_than_one_lot_after_a_share_credit_is_not_a_cash_shortage():
    for mode in ("floor", "ceil"):
        stress = StockExecutionStress(mode, False, True)
        result = run_case(
            [(0, "0.5"), (1, "0.60")], capital="20000", event=mixed(), stress=stress,
        )
        assert len(result.trades) == 1 and result.equity_curve[2].cash > 10000
        issue, = result.execution_events
        assert issue.reason == "research:star_minimum_quantity"
