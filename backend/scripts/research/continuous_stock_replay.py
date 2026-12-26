"""Research-only target continuity and accounting for the dynamic stock replay."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from itertools import groupby

from app.backtest import BacktestResult, TargetWeightSignal
from app.strategies import FactorScoreSpec
from scripts.research.dynamic_stock_universe import SelectionPath, append_decisions

FEE_RATES = (
    "commission_rate",
    "slippage_bps",
    "min_commission",
    "sell_stamp_duty_rate",
    "transfer_fee_rate",
    "exchange_fee_rate",
)


@dataclass(frozen=True)
class StockWindow:
    config: dict
    days: list[date]
    dates: list[date]
    specs: list[FactorScoreSpec]
    reset_signals: list[TargetWeightSignal]


def validate_windows(windows: list[StockWindow], sessions: list[date]) -> None:
    """The verified baseline already fixes sizing, constraints and the rebalance rule."""
    if (
        not windows
        or sessions != sorted(set(sessions))
        or [d for w in windows for d in w.days] != sessions
    ):
        raise ValueError("continuous replay requires consecutive non-overlapping sessions")
    keys = (
        "factor_specs",
        "top_n",
        "rebalance_interval",
        "portfolio_constraints",
        "lot_size",
        "fee_model_version",
        *FEE_RATES,
    )
    first = windows[0].config
    for window in windows:
        if any(window.config[k] != first[k] for k in keys):
            raise ValueError("inconsistent continuous replay contracts")
        if not window.days or window.dates != window.days[:: first["rebalance_interval"]]:
            raise ValueError("unexpected rebalance schedule")


def continuous_signals(
    con, windows: list[StockWindow], *, rank_buffer: bool
) -> list[TargetWeightSignal]:
    return continuous_signal_paths(con, windows, buffers=(rank_buffer,))[rank_buffer]


def continuous_signal_paths(
    con, windows: list[StockWindow], *, buffers: tuple[bool, ...] = (False, True)
) -> dict[bool, list[TargetWeightSignal]]:
    """Carry selections, including across refits. Only the engine knows actual holdings."""
    paths = {buffer: SelectionPath(buffer) for buffer in buffers}
    for window in windows:
        append_decisions(
            con, window.specs, window.dates, window.config["top_n"], list(paths.values())
        )
    return validate_signal_paths(windows, paths)


def validate_signal_paths(
    windows: list[StockWindow], paths: dict[bool, SelectionPath],
) -> dict[bool, list[TargetWeightSignal]]:
    # Check precomputed paths as strictly as standalone replays, independent of the
    # selection objects' final state. A refit may add exits, never change a Top N pick.
    dates = [day for window in windows for day in window.dates]
    reset = [s for w in windows for s in w.reset_signals if s.target_weight > 0]
    for buffer, path in paths.items():
        if path.rank_buffer != buffer:
            raise ValueError("mismatched continuous selection policy")
        if not buffer and [s for s in path.signals if s.target_weight > 0] != reset:
            raise ValueError("continuous Top N differs from reset targets")
        previous = set()
        groups = groupby(path.signals, key=lambda s: s.signal_date)
        for day, (actual, group) in zip(dates, groups, strict=True):
            daily = list(group)
            selected = {s.symbol for s in daily if s.target_weight > 0}
            exits = {s.symbol for s in daily if s.target_weight == 0}
            if day != actual or not selected or exits != previous - selected:
                raise ValueError(f"incomplete target transition on {day}")
            if not previous and daily != [s for s in reset if s.signal_date == day]:
                raise ValueError("first continuous selection differs from reset targets")
            if len(daily) != len(selected | exits):
                raise ValueError(f"ambiguous target transition on {day}")
            previous = selected
    return {buffer: path.signals for buffer, path in paths.items()}


def continuous_summary(result: BacktestResult, windows: list[StockWindow]) -> dict:
    """Keep the boundary day's P&L. All fees and slippage already affect NAV."""
    points = result.equity_curve
    if [p.trade_date for p in points] != [d for w in windows for d in w.days]:
        raise ValueError("continuous equity calendar mismatch")
    if not points or points[0].total_equity != result.initial_cash:
        raise ValueError("unexpected opening equity")
    equity = {p.trade_date: p.total_equity for p in points}
    prior = result.initial_cash
    periods = []
    for window in windows:
        start, end = window.days[0], window.days[-1]
        periods.append(
            dict(
                start=start,
                end=end,
                start_day_pnl=equity[start] - prior,
                net_return=equity[end] / prior - 1,
                end_equity=equity[end],
            )
        )
        prior = equity[end]
    notional = sum((t.quantity * t.fill_price for t in result.trades), Decimal())
    slippage = sum(
        (
            t.quantity * (t.fill_price - t.reference_price) * (1 if t.side == "buy" else -1)
            for t in result.trades
        ),
        Decimal(),
    )
    return dict(
        periods=periods,
        traded_notional=notional,
        slippage=slippage,
        execution_events=len(result.execution_events),
        terminal_market_value=points[-1].market_value,
    )
