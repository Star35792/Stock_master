from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import duckdb
import pytest

from app.backtest import DailyEventBacktestEngine, TargetWeightSignal
from scripts.research.challenge_volume_stability import (
    DividendScenarioAssumption,
    SuspensionScenarioAssumption,
    action_exposure,
    match_dividend_scenario,
    score_snapshot,
    suspended_marks,
)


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

        db.execute("""
            UPDATE market.daily_bar SET volume = 1000000, special_treatment_status = 'ST'
            WHERE trade_date > ?
        """, [cutoff])
        assert score_snapshot(db, cutoff) == baseline
        assert score_snapshot(db, date(2026, 9, 21)) == []
