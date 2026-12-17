from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import duckdb
import pytest

from app.backtest import DailyEventBacktestEngine, TargetWeightSignal
from app.backtest.engine import ResearchOpeningOrderPolicy
from scripts.research import challenge_volume_stability as study
from scripts.research.challenge_volume_stability import (
    DividendScenarioAssumption,
    SuspensionScenarioAssumption,
    action_exposure,
    match_dividend_scenario,
    score_snapshot,
    suspended_marks,
)


@pytest.mark.parametrize(
    ("opening", "slippage_bps", "candidate_fills"),
    [("10.20", "0", True), ("10.21", "0", False), ("10.20", "2", False)],
)
def test_two_percent_protection_keeps_frozen_quantity_and_reserve(
    opening: str, slippage_bps: str, candidate_fills: bool,
) -> None:
    signal_date, buy_date, sell_date = date(2026, 9, 21), date(2026, 9, 22), date(2026, 9, 23)
    symbol = "600017.SH"
    prices = [(signal_date, "10"), (buy_date, opening), (sell_date, "10.10")]
    bars = [SimpleNamespace(
        symbol=symbol, trade_date=day, open=Decimal(price), close=Decimal(price),
        adjust_type="none", is_suspended=False, limit_up=Decimal(11), limit_down=Decimal(9),
    ) for day, price in prices]
    signals = [
        TargetWeightSignal(signal_date, symbol, Decimal(1)),
        TargetWeightSignal(buy_date, symbol, Decimal(0)),
    ]
    options = dict(initial_cash=Decimal(10_220), slippage_bps=Decimal(slippage_bps))
    run_args = dict(
        bars=bars, signals=signals, execution_calendar={symbol: [d for d, _ in prices]},
        research_opening_orders=ResearchOpeningOrderPolicy(require_price_limits=True),
    )
    baseline = DailyEventBacktestEngine(**options).run(**run_args)
    protected = study.ProtectedOpeningBuyEngine(**options).run(**run_args)
    base_buy, protected_buy = baseline.frozen_opening_orders[0], protected.frozen_opening_orders[0]
    assert base_buy.buy_price_ceiling == Decimal("11.00")
    assert protected_buy.buy_price_ceiling == Decimal("10.20")
    assert protected_buy.quantity_delta == base_buy.quantity_delta == 900
    assert protected_buy.reserved_cash == base_buy.reserved_cash
    if candidate_fills:
        assert protected.trades == baseline.trades
        assert protected.frozen_opening_orders[1:] == baseline.frozen_opening_orders[1:]
    else:
        assert not protected.trades
        assert len(protected.execution_events) == 1
        assert protected.execution_events[0].reason == "modeled fill exceeds frozen buy ceiling"


def test_two_percent_comparison_rejects_mismatched_inputs(monkeypatch) -> None:
    def replay(connection, boundaries, assumptions, *, opening_price_arm):
        return {"signal_sha256": opening_price_arm, "scenarios": []}

    monkeypatch.setattr(study, "continuous_scenario", replay)
    with duckdb.connect() as db:
        assumptions = study.ContinuousScenarioAssumptions(dividends=[], suspensions=[])
        report = study.compare_opening_price_cap(db, [], assumptions)
    assert report["status"] == "comparison_input_mismatch"
    assert "paired_sharpe_differences" not in report


def test_ex_date_through_first_signal_cannot_create_entitlement() -> None:
    first = date(2026, 10, 27)
    symbol = "600017.SH"
    same_day = SimpleNamespace(
        symbol=symbol, action_type="cash_dividend", source_name="source",
        record_date=date(2026, 10, 26), ex_date=first, payment_date=date(2026, 11, 5),
    )
    following = SimpleNamespace(
        symbol=symbol, record_date=first, ex_date=date(2026, 10, 28),
    )
    exposed, prior = action_exposure([same_day, following], {symbol: first})
    assert exposed == [following]
    assert len(prior) == 1 and prior[0]["ex_date"] == first


def test_dividend_scenario_requires_exactly_one_compatible_market_action() -> None:
    assumption = DividendScenarioAssumption(
        symbol="600017.SH", market_source="trusted_source", disclosure_date=date(2026, 10, 20),
        record_date=date(2026, 10, 26), ex_date=date(2026, 10, 27), payment_date=date(2026, 10, 27),
        cash_per_share=Decimal("0.033"), notice="notice", raw_snapshot_id=1,
        notice_pdf_sha256="a" * 64,
    )
    action = SimpleNamespace(
        action_type="cash_dividend", symbol=assumption.symbol, ex_date=assumption.ex_date,
        source_name=assumption.market_source, cash_dividend=assumption.cash_per_share,
        record_date=None, payment_date=None, bonus_share_ratio=None, transfer_share_ratio=None,
        rights_issue_ratio=None, rights_issue_price=None, split_ratio=None,
    )
    assert match_dividend_scenario([action], [assumption])[0].record_date == assumption.record_date
    with pytest.raises(ValueError, match="unmatched or duplicate"):
        match_dividend_scenario([action, action], [assumption])
    with pytest.raises(ValueError, match="no matching market action"):
        match_dividend_scenario([], [assumption])
    action.payment_date = date(2026, 10, 28)
    with pytest.raises(ValueError, match="conflicts"):
        match_dividend_scenario([action], [assumption])
    action.payment_date = None
    action.bonus_share_ratio = Decimal("0.1")
    with pytest.raises(ValueError, match="conflicts"):
        match_dividend_scenario([action], [assumption])


def test_suspension_carries_last_close_and_waits_for_a_tradable_exit() -> None:
    symbol = "601326.SH"
    days = [date(2026, 10, day) for day in (19, 20, 21, 22, 23, 26)]
    calendar = {symbol: days}

    def bar(day: date, price: str, limit: str | None = None) -> SimpleNamespace:
        return SimpleNamespace(
            symbol=symbol, trade_date=day, adjust_type="none", is_suspended=False,
            open=Decimal(price), close=Decimal(price),
            limit_down=Decimal(limit) if limit else None,
        )

    bars = [
        bar(days[0], "10"), bar(days[1], "10"),
        bar(days[4], "9", "9"), bar(days[5], "8.50", "8.10"),
    ]
    assumption = SuspensionScenarioAssumption(
        symbol=symbol, first_suspended_date=days[2], resume_date=days[4],
        suspension_raw_snapshot_id=1, resumption_raw_snapshot_id=2,
        suspension_pdf_sha256="a" * 64, resumption_pdf_sha256="b" * 64,
    )
    marks = suspended_marks(bars, calendar, [], [assumption])
    assert [(mark.trade_date, mark.close, mark.is_suspended) for mark in marks] == [
        (days[2], Decimal(10), True), (days[3], Decimal(10), True),
    ]
    signals = [
        TargetWeightSignal(days[0], symbol, Decimal(1)),
        TargetWeightSignal(days[1], symbol, Decimal(0)),
    ]
    engine = DailyEventBacktestEngine(
        initial_cash=Decimal(1000), commission_rate=Decimal(0), slippage_bps=Decimal(0),
    )
    with pytest.raises(ValueError, match="missing trusted held-position bar"):
        engine.run(bars=bars, execution_calendar=calendar, signals=signals)
    run = engine.run(bars=bars + marks, execution_calendar=calendar, signals=signals)
    assert [(trade.trade_date, trade.side) for trade in run.trades] == [
        (days[1], "buy"), (days[5], "sell"),
    ]
    assert [point.total_equity for point in run.equity_curve] == [1000, 1000, 1000, 1000, 900, 850]
    assert [event.trade_date for event in run.execution_events] == days[2:5]
    with pytest.raises(ValueError, match="conflicts"):
        suspended_marks([*bars, bar(days[2], "0.90")], calendar, [], [assumption])
    with pytest.raises(ValueError, match="corporate action during"):
        suspended_marks(
            bars, calendar, [SimpleNamespace(symbol=symbol, ex_date=days[2])], [assumption]
        )


def test_score_uses_only_the_twenty_sessions_through_the_signal_date() -> None:
    with duckdb.connect() as db:
        db.execute("CREATE SCHEMA market")
        db.execute("""
            CREATE TABLE market.trading_calendar AS
            SELECT DATE '2026-09-01' + i::INTEGER AS trade_date, 'SH' AS exchange, true AS is_open
            FROM range(21) AS days(i)
        """)
        db.execute("""
            CREATE TABLE market.daily_bar AS
            SELECT symbol, trade_date, 'stock' AS security_type, 'none' AS adjust_type,
                   'trusted' AS quality_status, false AS is_suspect, false AS is_suspended,
                   100::DECIMAL(24,4) AS volume, 50000000 AS amount, 10 AS close,
                   CASE WHEN symbol = '000002.SZ' AND trade_date = DATE '2026-09-20'
                        THEN NULL ELSE 'normal' END AS special_treatment_status
            FROM market.trading_calendar
            CROSS JOIN (VALUES ('000001.SZ'), ('000002.SZ'), ('688137.SH')) AS stocks(symbol)
        """)
        cutoff = date(2026, 9, 20)
        baseline = score_snapshot(db, cutoff)
        assert baseline == [("000001.SZ", Decimal(0))]
        price_pool = [("000001.SZ", Decimal(0)), ("000002.SZ", Decimal(0))]
        assert score_snapshot(db, cutoff, require_normal_status=False) == price_pool

        db.execute("""
            UPDATE market.daily_bar SET volume = 1000000, special_treatment_status = 'ST'
            WHERE trade_date > ?
        """, [cutoff])
        assert score_snapshot(db, cutoff) == baseline
        assert score_snapshot(db, cutoff, require_normal_status=False) == price_pool
        assert score_snapshot(db, date(2026, 9, 21)) == []
        assert score_snapshot(db, date(2026, 9, 22), require_normal_status=False) == []


def test_drawdown_comparison_uses_the_same_complete_as_of_pool(monkeypatch) -> None:
    symbols = [f"{i:06}.SZ" for i in range(1, 13)]
    cutoff = date(2026, 9, 21)
    monkeypatch.setattr(study, "score_snapshot", lambda *_: [(s, Decimal(0)) for s in symbols])
    with duckdb.connect() as db:
        db.execute("CREATE SCHEMA market")
        db.execute("""
            CREATE TABLE market.trading_calendar AS
            SELECT DATE '2026-09-01' + i::INTEGER AS trade_date, 'SH' AS exchange, true AS is_open
            FROM range(22) AS days(i)
        """)
        db.execute("""
            CREATE TABLE market.prices_qfq AS
            SELECT symbol, trade_date, 'stock' AS security_type,
                   CASE WHEN trade_date = ? AND symbol = '000002.SZ'
                        THEN 8 ELSE 10 END::DECIMAL(24,10) AS close
            FROM market.trading_calendar CROSS JOIN (SELECT unnest(?) AS symbol) AS stocks
            WHERE symbol <> '000001.SZ' OR trade_date <> DATE '2026-09-01'
        """, [cutoff, symbols])
        evidence = study.drawdown_comparison_picks(db, cutoff)
        assert evidence["volume_pool_size"] == 12
        assert evidence["common_pool_size"] == 11
        assert evidence["baseline"] == symbols[1:11]
        assert evidence["low_drawdown"] == symbols[2:12]

        db.execute("UPDATE market.prices_qfq SET close = 1 WHERE trade_date > ?", [cutoff])
        assert study.drawdown_comparison_picks(db, cutoff) == evidence

        db.execute(
            "INSERT INTO market.prices_qfq SELECT * FROM market.prices_qfq WHERE trade_date = ?",
            [cutoff],
        )
        with pytest.raises(ValueError, match="duplicate QFQ signal input"):
            study.drawdown_comparison_picks(db, cutoff)


def test_comparison_only_reports_sharpe_for_matching_filled_cases(monkeypatch) -> None:
    day = date(2026, 9, 30)
    baseline = ["000001.SZ"]
    challenger = ["000002.SZ"]
    assumptions = study.ContinuousScenarioAssumptions(dividends=[], suspensions=[])
    monkeypatch.setattr(study, "drawdown_comparison_picks", lambda *_: {
        "signal_date": day, "common_pool_size": 10,
        "baseline": baseline, "low_drawdown": challenger,
    })

    def replay(connection, days, events, *, selections):
        is_baseline = selections == {day: baseline}
        assert (is_baseline or selections == {day: challenger}) and events is assumptions
        case = {
            "execution_case": "frozen", "slippage_bps": 2, "dividend_tax_reserve_rate": 0,
            "equity_dates_sha256": "a" * 64,
        }
        return {"scenarios": [
            {**case, "status": "simulated_fills", "sharpe_ratio": Decimal(1 if is_baseline else 2)},
            {**case, "slippage_bps": 15, "status": "no_fills" if is_baseline else "simulated_fills",
             "sharpe_ratio": None if is_baseline else Decimal(3)},
            {**case, "dividend_tax_reserve_rate": 20, "status": "simulated_fills",
             "sharpe_ratio": Decimal(3), "equity_dates_sha256": ("a" if is_baseline else "b") * 64},
        ]}

    monkeypatch.setattr(study, "continuous_scenario", replay)
    result = study.compare_low_drawdown(None, [day, date(2026, 10, 9)], assumptions)
    assert result["status"] == "paired_diagnostic_only"
    assert result["paired_sharpe_differences"] == [{
        "execution_case": "frozen", "slippage_bps": 2, "dividend_tax_reserve_rate": 0,
        "equity_dates_sha256": "a" * 64, "low_drawdown_minus_baseline_sharpe": Decimal(1),
    }]


def test_inverse_volatility_targets_keep_the_budget_and_apply_cap() -> None:
    amplitudes = [Decimal(v) for v in ("0.01", 2, 2, 2, 2, 2, 20, 20, 20, 20)]
    closes = {
        f"{i:06}.SZ": [Decimal(100) + amplitude * (day % 2) for day in range(21)]
        for i, amplitude in enumerate(amplitudes, start=1)
    }
    weights, policy = study.inverse_volatility_weights(closes)
    assert weights.keys() == closes.keys()
    assert sum(weights.values()) == Decimal("0.5")
    assert weights["000001.SZ"] == max(weights.values()) == Decimal("0.075")
    assert min(weights.values()) >= Decimal("0.025")
    assert policy == "capped_shrink"

    flat = {symbol: [Decimal(100)] * 21 for symbol in closes}
    weights, policy = study.inverse_volatility_weights(flat)
    assert weights == dict.fromkeys(closes, Decimal("0.05"))
    assert policy == "zero_median_equal"


def test_inverse_volatility_preserves_basket_and_blocks_missing_history(monkeypatch) -> None:
    day = date(2026, 9, 21)
    dates = [day, date(2026, 9, 22)]
    symbols = [f"{i:06}.SZ" for i in range(1, 12)]
    assumptions = study.ContinuousScenarioAssumptions(dividends=[], suspensions=[])
    calls = []
    monkeypatch.setattr(study, "score_snapshot", lambda *_: [(s, Decimal(0)) for s in symbols])

    def replay(connection, boundaries, events, *, selections, weights_by_date=None):
        assert boundaries == dates and events is assumptions
        calls.append((selections, weights_by_date))
        return {"scenarios": [{
            "execution_case": "frozen", "slippage_bps": 2, "dividend_tax_reserve_rate": 0,
            "equity_dates_sha256": "a" * 64, "status": "simulated_fills",
            "sharpe_ratio": Decimal(2 if weights_by_date else 1),
        }]}

    monkeypatch.setattr(study, "continuous_scenario", replay)
    with duckdb.connect() as db:
        db.execute("CREATE SCHEMA market")
        db.execute("""
            CREATE TABLE market.trading_calendar AS
            SELECT DATE '2026-09-01' + i::INTEGER AS trade_date, 'SH' AS exchange, true AS is_open
            FROM range(22) AS days(i)
        """)
        db.execute("""
            CREATE TABLE market.prices_qfq AS
            SELECT symbol, trade_date, 'stock' AS security_type, 100::DECIMAL(24,10) AS close
            FROM market.trading_calendar CROSS JOIN (SELECT unnest(?) AS symbol) AS stocks
        """, [symbols])
        report = study.compare_inverse_volatility(db, dates, assumptions)
        assert calls == [({day: symbols[:10]}, None), ({day: symbols[:10]}, {
            day: dict.fromkeys(symbols[:10], Decimal("0.05")),
        })]
        paired = report["paired_sharpe_differences"]
        assert paired[0]["inverse_volatility_minus_baseline_sharpe"] == 1
        assert report["execution_eligible"] is False

        db.execute("UPDATE market.prices_qfq SET close=1 WHERE trade_date > ?", [day])
        assert study.compare_inverse_volatility(db, dates, assumptions) == report

        calls.clear()
        db.execute(
            "DELETE FROM market.prices_qfq WHERE symbol=? AND trade_date=?", [symbols[0], day],
        )
        blocked = study.compare_inverse_volatility(db, dates, assumptions)
        assert blocked["status"] == "blocked_signal_input"
        assert blocked["missing_history_symbols"] == [symbols[0]]
        assert calls == []
