"""Contract tests for the PIT suspension execution-calendar fix (step 3 P1-2).

A newly backfilled delisted stock can enter the historical pool, be bought on
its last tradable day and then stay suspended far longer than the replay's
two-day frozen-mark carry. The exchange-wide calendar still demanded a held-
position bar on those sessions. The fix removes per-symbol suspended sessions
from the execution calendar using the PIT status snapshot; it never synthesizes
a suspended bar and never relaxes the engine's own checks.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest

from app.backtest import DailyEventBacktestEngine, TargetWeightSignal
from scripts.research import replay_dynamic_stock_pool as replay

_DAYS = [date(2023, 5, day) for day in range(2, 10)]
_A, _B = "AAA.SH", "BBB.SH"
_SUSPENDED = frozenset((_A, day) for day in _DAYS[2:6])


def _bar(symbol: str, day: date, price: str) -> SimpleNamespace:
    return SimpleNamespace(
        symbol=symbol, trade_date=day, open=Decimal(price), close=Decimal(price),
    )


def _status_connection(tmp_path: Path) -> duckdb.DuckDBPyConnection:
    """Mirror the replay's ATTACH ... AS control (READ_ONLY) catalog layout."""
    control = tmp_path / "control.duckdb"
    writer = duckdb.connect(str(control))
    writer.execute("CREATE SCHEMA market")
    writer.execute(
        "CREATE TABLE market.security_status_event "
        "(symbol VARCHAR, trade_date DATE, status VARCHAR, source_name VARCHAR, batch_id INTEGER)"
    )
    writer.executemany(
        "INSERT INTO market.security_status_event VALUES (?, ?, ?, ?, ?)",
        [
            (_A, _DAYS[0], "st", "baostock", 1),
            (_A, _DAYS[1], "st", "baostock", 1),
            *[(_A, day, "suspended", "baostock", 1) for day in _DAYS[2:6]],
            (_A, _DAYS[6], "normal", "baostock", 1),
            (_A, _DAYS[7], "delisted", "baostock", 2),
            (_B, _DAYS[0], "normal", "baostock", 1),
        ],
    )
    writer.close()
    con = duckdb.connect(":memory:")
    con.execute(f"ATTACH '{control.as_posix()}' AS control (READ_ONLY)")
    return con


def test_continuous_path_also_opts_into_the_pit_calendar(monkeypatch) -> None:
    seen = {}

    def fake(*args, **kwargs):
        seen.update(kwargs)
        raise RuntimeError("stop at market inputs")

    monkeypatch.setattr(replay, "_market_groups", fake)
    window = SimpleNamespace(config={}, reset_signals=[])
    with pytest.raises(RuntimeError, match="stop at market inputs"):
        replay._compare_paths(
            None, [window], [], None, {False: [], True: []},
            status_audit=False, first_audited_reset=None,
        )
    assert seen["exclude_suspended"] is True


def test_pit_suspended_days_reads_only_snapshot_nontradable_states(tmp_path) -> None:
    con = _status_connection(tmp_path)
    assert replay.pit_suspended_days(con, [_A, _B], _DAYS[0], _DAYS[-1]) == frozenset(
        {*_SUSPENDED, (_A, _DAYS[7])}
    )
    # A bounded range must not leak later sessions into the decision.
    assert replay.pit_suspended_days(con, [_A], _DAYS[0], _DAYS[1]) == frozenset()
    con.close()


def test_tradable_calendar_removes_only_the_symbols_suspended_sessions() -> None:
    calendar = {_A: list(_DAYS), _B: list(_DAYS)}
    result = replay.tradable_calendar(calendar, _SUSPENDED)
    assert result[_A] == [_DAYS[0], _DAYS[1], _DAYS[6], _DAYS[7]]
    assert result[_B] == _DAYS
    assert calendar[_A] == _DAYS  # pure function, no in-place mutation


_A_TRADABLE = [_DAYS[0], _DAYS[1], _DAYS[6], _DAYS[7]]


def _engine_inputs(calendar):
    # Bars are fixed by the data, never by the calendar under test: there is no
    # bar on a suspended session regardless of which execution calendar is used.
    bars = [_bar(_B, day, "10") for day in _DAYS]
    bars += [_bar(_A, day, "10" if day != _DAYS[6] else "8") for day in _A_TRADABLE]
    signals = [
        TargetWeightSignal(_DAYS[0], _A, Decimal("0.5")),
        TargetWeightSignal(_DAYS[4], _A, Decimal(0)),
    ]
    return bars, signals


def test_engine_raises_under_exchange_calendar_without_a_suspended_bar() -> None:
    bars, signals = _engine_inputs({_A: list(_DAYS), _B: list(_DAYS)})
    with pytest.raises(ValueError, match="missing trusted held-position bar"):
        DailyEventBacktestEngine(initial_cash=Decimal(100_000)).run(
            bars=bars, signals=signals,
            execution_calendar={_A: list(_DAYS), _B: list(_DAYS)},
        )


def test_tradable_calendar_carries_last_close_and_defers_exit_to_resumption() -> None:
    calendar = replay.tradable_calendar({_A: list(_DAYS), _B: list(_DAYS)}, _SUSPENDED)
    bars, signals = _engine_inputs(calendar)
    result = DailyEventBacktestEngine(
        initial_cash=Decimal(100_000), commission_rate=Decimal(0), slippage_bps=Decimal(0),
    ).run(bars=bars, signals=signals, execution_calendar=calendar)
    held = {(p.symbol, p.trade_date): p for p in result.positions}
    for day in _DAYS[2:6]:
        assert held[(_A, day)].close == Decimal("10")
    sells = [t for t in result.trades if t.symbol == _A and t.side == "sell"]
    assert [t.trade_date for t in sells] == [_DAYS[6]]
    assert sells[0].reference_price == Decimal("8")


def _verify_connection(delist_date: date):
    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE panel (symbol VARCHAR, trade_date DATE)")
    con.executemany(
        "INSERT INTO panel VALUES (?, ?)",
        [(_A, day) for day in (_DAYS[0], _DAYS[1], _DAYS[6], _DAYS[7])],
    )
    con.execute(
        "CREATE TABLE security (symbol VARCHAR, list_date DATE, delist_date DATE)"
    )
    con.execute(
        "INSERT INTO security VALUES (?, ?, ?)", [_A, _DAYS[0], delist_date]
    )
    return con


def _held_result(day: date):
    return SimpleNamespace(
        positions=[SimpleNamespace(symbol=_A, trade_date=day)], trades=[]
    )


def test_verify_execution_requires_pit_evidence_for_suspended_hold() -> None:
    con = _verify_connection(_DAYS[-1])
    with pytest.raises(ValueError, match="unsupported held mark"):
        replay.verify_execution(con, _held_result(_DAYS[3]), {}, {})
    replay.verify_execution(con, _held_result(_DAYS[3]), {}, {}, _SUSPENDED)
    con.close()


def test_verify_execution_still_rejects_a_hold_after_delisting() -> None:
    con = _verify_connection(_DAYS[3])
    with pytest.raises(ValueError, match="unsupported held mark"):
        replay.verify_execution(con, _held_result(_DAYS[3]), {}, {}, _SUSPENDED)
    con.close()
