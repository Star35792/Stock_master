from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_CEILING, ROUND_DOWN, Decimal
from typing import Any, Literal, TypeGuard

from app.backtest.cash_dividend import (
    CashDividendAccrual,
    ResearchCashDividend,
    ResearchCashDividendLedger,
)
from app.backtest.fees import (
    LINEAR_COMMISSION_V1,
    FeeModel,
    FeeResult,
    build_fee_model,
)
from app.backtest.stock_grid import StockSessionGrid
from app.backtest.stock_scenario import StockReplayScenario
from app.backtest.tradability import AShareTradabilityPolicy
from app.portfolio import PortfolioAsset, PortfolioBuilder, PortfolioConstraints, PortfolioTarget

ENGINE_VERSION = "daily_event_v4"


def _positive_decimal(value: object) -> TypeGuard[Decimal]:
    return isinstance(value, Decimal) and value.is_finite() and value > 0


def _is_open_date(days: tuple[date, ...], day: date) -> bool:
    index = bisect_left(days, day)
    return index < len(days) and days[index] == day


@dataclass(frozen=True)
class TargetWeightSignal:
    signal_date: date
    symbol: str
    target_weight: Decimal


@dataclass(frozen=True)
class BacktestTrade:
    signal_date: date
    trade_date: date
    symbol: str
    side: str
    quantity: int
    reference_price: Decimal
    fill_price: Decimal
    commission: Decimal
    cash_after: Decimal


@dataclass(frozen=True)
class PositionSnapshot:
    trade_date: date
    symbol: str
    quantity: int
    close: Decimal
    market_value: Decimal


@dataclass(frozen=True)
class EquitySnapshot:
    trade_date: date
    cash: Decimal
    market_value: Decimal
    total_equity: Decimal
    dividend_receivable: Decimal = Decimal(0)


@dataclass(frozen=True)
class BacktestExecutionEvent:
    signal_date: date
    trade_date: date
    symbol: str
    side: Literal["buy", "sell", "target"]
    target_weight: Decimal
    status: Literal[
        "retry_scheduled", "blocked_final", "superseded", "no_longer_needed"
    ]
    reason: str
    next_execution_date: date | None = None


@dataclass(frozen=True)
class ResearchOpeningOrderPolicy:
    """Compare fixed pre-auction quantities under declared fill assumptions."""

    require_price_limits: bool = False
    price_tick: Decimal = Decimal("0.01")
    cash_floor_peak_fraction: Decimal | None = None
    exit_below_cash_floor: bool = False
    sell_open_delay: int = 0
    cash_stress_growth_factor: Decimal | None = None

    def __post_init__(self) -> None:
        if self.price_tick not in {Decimal("0.01"), Decimal("0.001")}:
            raise ValueError("unsupported research opening-order tick")
        fraction = self.cash_floor_peak_fraction
        if fraction is not None and (not fraction.is_finite() or not 0 <= fraction <= 1):
            raise ValueError("cash floor peak fraction must be between zero and one")
        if self.exit_below_cash_floor and fraction is None:
            raise ValueError("cash floor exits require a cash floor")
        if self.sell_open_delay < 0:
            raise ValueError("sell open delay cannot be negative")
        growth = self.cash_stress_growth_factor
        if growth is not None and (
            not growth.is_finite() or growth < 1 or not self.exit_below_cash_floor
            or fraction is None or not 0 < fraction < 1
        ):
            raise ValueError("cash stress requires growth >= 1 and a single-asset cash floor exit")

    def required_cash_reserve(self, prior_peak_equity: Decimal) -> Decimal:
        fraction = self.cash_floor_peak_fraction
        if fraction is None:
            return Decimal(0)
        return (prior_peak_equity * fraction).quantize(
            Decimal("0.01"), rounding=ROUND_CEILING,
        )

    def spendable_buy_cash(self, cash: Decimal, prior_peak_equity: Decimal) -> Decimal:
        if self.cash_floor_peak_fraction is None:
            return cash
        return max(Decimal(0), cash - self.required_cash_reserve(prior_peak_equity))

    def cash_stress_budget(
        self, cash: Decimal, peak: Decimal, receivable: Decimal,
    ) -> "CashStressBudget | None":
        if self.cash_stress_growth_factor is None:
            return None
        fraction = self.cash_floor_peak_fraction
        assert fraction is not None
        return CashStressBudget(cash, peak, receivable, fraction, self.cash_stress_growth_factor)


@dataclass(frozen=True)
class CashStressBudget:
    """Settled cash required after further repricing and total noncash loss."""

    cash: Decimal
    peak: Decimal
    receivable: Decimal
    retained_fraction: Decimal
    growth: Decimal

    def fits(self, reserved: Decimal, marked_position: Decimal) -> bool:
        cash = self.cash - reserved
        stressed_peak = max(self.peak, cash + self.receivable + marked_position * self.growth)
        return cash > self.retained_fraction * stressed_peak


@dataclass(frozen=True)
class FrozenOpeningOrder:
    signal_date: date
    execution_date: date
    symbol: str
    quantity_delta: int
    buy_price_ceiling: Decimal | None
    reserved_cash: Decimal


@dataclass(frozen=True)
class CashFloorExit:
    trigger_date: date
    sell_signal_date: date


@dataclass(frozen=True)
class PendingOpeningOrder:
    order: FrozenOpeningOrder
    next_execution_date: date


@dataclass(frozen=True)
class BacktestResult:
    initial_cash: Decimal
    final_equity: Decimal
    total_return: Decimal
    trades: list[BacktestTrade]
    positions: list[PositionSnapshot]
    equity_curve: list[EquitySnapshot]
    execution_events: list[BacktestExecutionEvent] = field(default_factory=list)
    research_dividends: tuple[CashDividendAccrual, ...] = ()
    frozen_opening_orders: tuple[FrozenOpeningOrder, ...] = ()
    cash_floor_exits: tuple[CashFloorExit, ...] = ()
    closing_opening_orders: dict[date, tuple[PendingOpeningOrder, ...]] = field(
        default_factory=dict,
    )


class DailyEventBacktestEngine:
    def __init__(
        self,
        *,
        initial_cash: Decimal,
        commission_rate: Decimal = Decimal("0.0003"),
        slippage_bps: Decimal = Decimal("2"),
        lot_size: int = 100,
        fee_model: FeeModel | None = None,
        tradability_policy: AShareTradabilityPolicy | None = None,
        portfolio_constraints: PortfolioConstraints | None = None,
        security_profiles: dict[str, tuple[str, str]] | None = None,
    ) -> None:
        if initial_cash <= 0:
            raise ValueError("initial_cash must be positive")
        if lot_size <= 0:
            raise ValueError("lot_size must be positive")
        self.initial_cash = initial_cash
        self.lot_size = lot_size
        if fee_model is not None:
            self.fee_model = fee_model
        else:
            if commission_rate < 0:
                raise ValueError("commission_rate must be non-negative")
            if slippage_bps < 0:
                raise ValueError("slippage_bps must be non-negative")
            self.fee_model = build_fee_model(
                fee_model_version=LINEAR_COMMISSION_V1,
                commission_rate=commission_rate,
                slippage_bps=slippage_bps,
            )
        self.tradability_policy = tradability_policy or AShareTradabilityPolicy()
        # Optional same-source portfolio construction: when set, every
        # execution day's pending targets go through PortfolioBuilder so the
        # backtest honours the same symbol/industry/type/cash constraints as
        # the paper path. Profiles map symbol -> (security_type, industry).
        self.portfolio_constraints = portfolio_constraints
        self.security_profiles = security_profiles or {}
        self.portfolio_builder = PortfolioBuilder() if portfolio_constraints else None

    def run(
        self,
        *,
        bars: list[Any] | StockSessionGrid,
        signals: list[TargetWeightSignal],
        execution_calendar: Mapping[str, Sequence[date]],
        research_cash_dividends: Sequence[ResearchCashDividend] = (),
        assumed_dividend_tax_rate: Decimal = Decimal(0),
        research_opening_orders: ResearchOpeningOrderPolicy | None = None,
        research_observed_through: date | None = None,
        stock_scenario: StockReplayScenario | None = None,
    ) -> BacktestResult:
        grid = bars if isinstance(bars, StockSessionGrid) else None
        if grid and (
            stock_scenario is None or stock_scenario.use_plan_quantities is not True
            or execution_calendar is not grid.calendar
            or getattr(self.tradability_policy, "grid", None) is not grid
        ):
            raise ValueError("stock grid requires its own calendar, audit and plan quantities")
        use_plan_quantities = stock_scenario is not None and stock_scenario.use_plan_quantities
        stress = stock_scenario.stress if stock_scenario is not None else None
        if stock_scenario is not None:
            if use_plan_quantities and self.portfolio_constraints is None:
                raise ValueError("plan quantities require portfolio constraints")
            if research_cash_dividends or research_opening_orders:
                raise ValueError("stock replay cannot mix settlement or opening scenarios")
            if not grid and any(
                bar.adjust_type != "none" or bar.security_type != "stock" for bar in bars
            ):
                raise ValueError("stock replay requires unadjusted stock bars")
        if research_cash_dividends and self.portfolio_constraints is not None:
            raise ValueError("research cash dividends require unconstrained target weights")
        if research_opening_orders and self.portfolio_constraints is not None:
            raise ValueError("fixed opening orders require unconstrained target weights")
        if research_observed_through is not None:
            if research_opening_orders is None:
                raise ValueError("an observed close requires research opening orders")
            if (
                any(bar.trade_date > research_observed_through for bar in bars)
                or any(signal.signal_date > research_observed_through for signal in signals)
                or any(
                    event.ex_date > research_observed_through for event in research_cash_dividends
                )
            ):
                raise ValueError("market inputs extend beyond the observed research close")
        dividend_symbols = {event.symbol for event in research_cash_dividends}
        bars_by_date: dict[date, dict[str, Any]] = defaultdict(dict)
        for bar in () if grid else bars:
            if bar.symbol in dividend_symbols and getattr(bar, "adjust_type", None) != "none":
                raise ValueError(f"research cash dividends require unadjusted bars: {bar.symbol}")
            if bar.symbol in bars_by_date[bar.trade_date]:
                raise ValueError(
                    "duplicate market bar: "
                    f"{bar.symbol} {bar.trade_date.isoformat()}"
                )
            bars_by_date[bar.trade_date][bar.symbol] = bar
        signals_by_date: dict[date, list[TargetWeightSignal]] = defaultdict(list)
        seen_signals: set[tuple[date, str]] = set()
        for signal in signals:
            if signal.target_weight < 0 or signal.target_weight > 1:
                raise ValueError("target_weight must be between 0 and 1")
            signal_key = (signal.signal_date, signal.symbol)
            if signal_key in seen_signals:
                raise ValueError(
                    "duplicate target signal: "
                    f"{signal.symbol} {signal.signal_date.isoformat()}"
                )
            seen_signals.add(signal_key)
            signals_by_date[signal.signal_date].append(signal)
        for trade_date, daily_signals in signals_by_date.items():
            total_weight = sum(
                (signal.target_weight for signal in daily_signals),
                Decimal(),
            )
            if total_weight > 1:
                raise ValueError(f"target weights exceed 1 on {trade_date.isoformat()}")

        missing_calendars = sorted(
            {signal.symbol for signal in signals} - set(execution_calendar)
        )
        if missing_calendars:
            raise ValueError(
                "execution calendar is required for every signal symbol: "
                + ", ".join(missing_calendars)
            )
        empty_calendars = sorted(
            symbol for symbol, days in execution_calendar.items() if not days
        )
        if empty_calendars:
            raise ValueError(
                "execution calendar must contain open dates: "
                + ", ".join(empty_calendars)
            )
        calendars = grid.calendar if grid else {
            symbol: tuple(sorted(set(days)))
            for symbol, days in execution_calendar.items()
        }
        exit_symbol = None
        if research_opening_orders is not None and research_opening_orders.exit_below_cash_floor:
            if len(calendars) != 1 or any(bar.symbol not in calendars for bar in bars):
                raise ValueError("cash floor exits require a single security")
            exit_symbol = next(iter(calendars))
        timeline = grid.days if grid else sorted(
            set(bars_by_date).union(
                day for days in calendars.values() for day in days
            )
        )
        if research_observed_through is not None:
            # Future calendar dates may schedule orders, but do not advance the ledger.
            timeline = timeline[:bisect_right(timeline, research_observed_through)]
        dividend_ledger = ResearchCashDividendLedger(
            research_cash_dividends, tax_rate=assumed_dividend_tax_rate, calendars=calendars
        )

        cash = self.initial_cash
        highest_close_equity = self.initial_cash
        quantities: dict[str, int] = defaultdict(int)
        last_close: dict[str, Decimal] = {}
        pending_targets: dict[str, tuple[date, Decimal, date]] = {}
        frozen_orders: dict[str, FrozenOpeningOrder] = {}
        frozen_history: list[FrozenOpeningOrder] = []
        retry_sell_only: set[str] = set()
        trades: list[BacktestTrade] = []
        positions: list[PositionSnapshot] = []
        equity_curve: list[EquitySnapshot] = []
        execution_events: list[BacktestExecutionEvent] = []
        active_cash_floor_exit = False
        cash_floor_exits: list[CashFloorExit] = []
        closing_opening_orders: dict[date, tuple[PendingOpeningOrder, ...]] = {}

        for trade_date in timeline:
            if grid:
                needed = {s for s, q in quantities.items() if q}
                needed.update(s for s, t in pending_targets.items() if t[2] == trade_date)
                daily_bars = grid.session(trade_date, needed)
            else:
                daily_bars = bars_by_date.get(trade_date, {})
            missing_held_bars = sorted(
                symbol for symbol, quantity in quantities.items()
                if quantity > 0
                and symbol not in daily_bars
                and _is_open_date(calendars[symbol], trade_date)
            )
            if missing_held_bars:
                raise ValueError(
                    "missing trusted held-position bar on open date "
                    f"{trade_date.isoformat()}: {', '.join(missing_held_bars)}"
                )
            dividend_ledger.accrue_at_open(trade_date)
            distribution = Decimal()
            if stock_scenario is not None and trade_date in stock_scenario.events:
                distribution = stock_scenario.apply_at_open(
                    trade_date, quantities,
                    {s for s in stock_scenario.events[trade_date]
                     if s in daily_bars and not daily_bars[s].is_suspended},
                )
            executable = {
                symbol: target
                for symbol, target in pending_targets.items()
                if target[2] == trade_date
            }
            missing_execution_bars = sorted(s for s in executable if s not in daily_bars)
            if missing_execution_bars:
                raise ValueError(
                    "missing trusted execution bar on scheduled trade date "
                    f"{trade_date.isoformat()}: {', '.join(missing_execution_bars)}"
                )
            # Only opening-time sizing needs NAV. Preserve the position summation
            # order after share distributions and before cash settles at the close.
            if executable and research_opening_orders is None:
                opening_equity = cash + dividend_ledger.receivable + sum(
                    Decimal(quantity) * (
                        daily_bars[symbol].open if symbol in daily_bars
                        else last_close.get(symbol, Decimal())
                    )
                    for symbol, quantity in quantities.items()
                )
            plan_targets: dict[str, PortfolioTarget] = {}
            if self.portfolio_constraints is not None and executable:
                requested_symbols = executable.keys()
                executable, plan_targets = self._apply_portfolio_constraints(
                    executable=executable,
                    industries=(
                        stock_scenario.industries[trade_date] if stock_scenario else None
                    ),
                    daily_bars=daily_bars,
                    opening_equity=opening_equity,
                    cash=cash,
                    quantities=quantities,
                    last_close=last_close,
                )
                if use_plan_quantities and (missing := requested_symbols - plan_targets.keys()):
                    raise ValueError(f"missing portfolio targets: {sorted(missing)}")
            orders = []
            for symbol, (signal_date, target_weight, _) in executable.items():
                reference_price = daily_bars[symbol].open
                if research_opening_orders is None:
                    if use_plan_quantities:
                        # The plan already rounded to lots. Inverting its weight
                        # via a different NAV precision can lose a whole lot.
                        target_quantity = plan_targets[symbol].target_quantity
                    else:
                        target_quantity = self._round_lot(
                            opening_equity * target_weight / reference_price
                        )
                    quantity_delta = target_quantity - quantities[symbol]
                else:
                    quantity_delta = frozen_orders[symbol].quantity_delta
                if symbol in retry_sell_only and quantity_delta >= 0:
                    pending_targets.pop(symbol, None)
                    retry_sell_only.discard(symbol)
                    execution_events.append(BacktestExecutionEvent(
                        signal_date=signal_date,
                        trade_date=trade_date,
                        symbol=symbol,
                        side="sell",
                        target_weight=target_weight,
                        status="no_longer_needed",
                        reason="target no longer requires a sell at the current equity",
                    ))
                    continue
                if quantity_delta:
                    orders.append(
                        (quantity_delta > 0, symbol, signal_date, quantity_delta)
                    )
                else:
                    pending_targets.pop(symbol, None)
            orders.sort(key=lambda order: (order[0], order[1], order[2]))

            opening_buy_cash = cash
            unfilled_full_exit_signal_date = None
            for is_buy, symbol, signal_date, quantity_delta in orders:
                bar = daily_bars[symbol]
                reference_price = bar.open
                side = "buy" if is_buy else "sell"
                block_reason = None
                fee_result = None
                if research_opening_orders is not None:
                    frozen_order = frozen_orders[symbol]
                    sell_open_delay = research_opening_orders.sell_open_delay
                    if not is_buy and sell_open_delay and (
                        bisect_left(calendars[symbol], trade_date)
                        - bisect_left(calendars[symbol], frozen_order.execution_date)
                        < sell_open_delay
                    ):
                        block_reason = "frozen sell opening unavailable in stress"
                    elif getattr(bar, "is_suspended", False):
                        block_reason = "security is suspended"
                    else:
                        available_cash = cash
                        if is_buy:
                            available_cash = research_opening_orders.spendable_buy_cash(
                                min(cash, opening_buy_cash), highest_close_equity,
                            )
                        fee_result, block_reason = self._quote_frozen_opening_order(
                            frozen_order, bar, available_cash, research_opening_orders,
                        )
                if stress and stress.decline_rights and stock_scenario:
                    event = stock_scenario.events.get(trade_date, {}).get(symbol)
                    if event and event.priced_rights:
                        # A stored price band is not evidence of subscription or
                        # of a reliable execution price. Keep the usual sell retry.
                        block_reason = "research:declined_rights_ex_date"
                if block_reason is None:
                    tradability = self.tradability_policy.check(bar)
                    if (is_buy and not tradability.can_buy) or (
                        not is_buy and not tradability.can_sell
                    ):
                        block_reason = (
                            tradability.reason or "trade unavailable under tradability policy"
                        )
                if block_reason is not None:
                    target_weight = executable[symbol][1]
                    retry_date = None
                    if not is_buy:
                        retry_date = self._next_execution_date(
                            symbol=symbol, signal_date=trade_date, calendars=calendars,
                        )
                    if retry_date is None:
                        if not is_buy and symbol == exit_symbol and target_weight == 0:
                            unfilled_full_exit_signal_date = signal_date
                        pending_targets.pop(symbol, None)
                        frozen_orders.pop(symbol, None)
                        retry_sell_only.discard(symbol)
                    else:
                        pending_targets[symbol] = (signal_date, target_weight, retry_date)
                        retry_sell_only.add(symbol)
                    execution_events.append(BacktestExecutionEvent(
                        signal_date=signal_date,
                        trade_date=trade_date,
                        symbol=symbol,
                        side=side,
                        target_weight=target_weight,
                        status="retry_scheduled" if retry_date else "blocked_final",
                        reason=block_reason,
                        next_execution_date=retry_date,
                    ))
                    continue
                if research_opening_orders is not None:
                    if fee_result is None:
                        raise RuntimeError("frozen order reached execution without a quote")
                    quantity = abs(quantity_delta)
                    if not is_buy and quantity > quantities[symbol]:
                        raise ValueError(f"frozen sell exceeds shares held: {symbol}")
                elif is_buy:
                    quantity, fee_result = self._affordable_buy(
                        desired_quantity=quantity_delta,
                        reference_price=reference_price,
                        cash=cash,
                        symbol=symbol,
                        security_type=getattr(bar, "security_type", None),
                        trade_date=trade_date,
                    )
                    if quantity == 0:
                        pending_targets.pop(symbol, None)
                        retry_sell_only.discard(symbol)
                        execution_events.append(BacktestExecutionEvent(
                            signal_date=signal_date,
                            trade_date=trade_date,
                            symbol=symbol,
                            side=side,
                            target_weight=executable[symbol][1],
                            status="blocked_final",
                            reason=(
                                "research:star_minimum_quantity"
                                if stress and stress.reject_quantity(
                                    symbol, side, quantity_delta, quantities[symbol],
                                ) else "insufficient cash for one lot including fees"
                            ),
                        ))
                        continue
                else:
                    quantity = min(abs(quantity_delta), quantities[symbol])

                if stress and stress.reject_quantity(symbol, side, quantity, quantities[symbol]):
                    # Below-minimum partial orders are terminal, not limit-down
                    # retries. A later signal may still request a valid full exit.
                    pending_targets.pop(symbol, None)
                    retry_sell_only.discard(symbol)
                    execution_events.append(BacktestExecutionEvent(
                        signal_date=signal_date, trade_date=trade_date, symbol=symbol,
                        side=side, target_weight=executable[symbol][1], status="blocked_final",
                        reason="research:star_minimum_quantity",
                    ))
                    continue
                if fee_result is None:
                    fee_result = self.fee_model.apply(
                        reference_price=reference_price,
                        quantity=quantity,
                        side=side,
                        symbol=symbol,
                        security_type=getattr(bar, "security_type", None),
                        trade_date=trade_date,
                    )
                fill_price = fee_result.fill_price
                commission = fee_result.total_fee
                amount = Decimal(quantity) * fill_price
                if is_buy:
                    cash -= amount + commission
                    opening_buy_cash -= amount + commission
                    quantities[symbol] += quantity
                else:
                    cash += amount - commission
                    quantities[symbol] -= quantity
                trades.append(
                    BacktestTrade(
                        signal_date=signal_date,
                        trade_date=trade_date,
                        symbol=symbol,
                        side=side,
                        quantity=quantity,
                        reference_price=reference_price,
                        fill_price=fill_price,
                        commission=commission,
                        cash_after=cash,
                    )
                )
                pending_targets.pop(symbol, None)
                frozen_orders.pop(symbol, None)
                retry_sell_only.discard(symbol)

            cash += distribution + dividend_ledger.settle_at_close(trade_date, quantities)
            for symbol, bar in daily_bars.items():
                last_close[symbol] = bar.close
            market_value = Decimal()
            for symbol in sorted(needed.intersection(quantities) if grid else quantities):
                quantity = quantities[symbol]
                if quantity == 0 or symbol not in last_close:
                    continue
                value = Decimal(quantity) * last_close[symbol]
                market_value += value
                positions.append(
                    PositionSnapshot(
                        trade_date=trade_date,
                        symbol=symbol,
                        quantity=quantity,
                        close=last_close[symbol],
                        market_value=value,
                    )
                )
            total_equity = cash + market_value + dividend_ledger.receivable
            if research_opening_orders is not None:
                highest_close_equity = max(highest_close_equity, total_equity)
            equity_curve.append(
                EquitySnapshot(
                    trade_date=trade_date,
                    cash=cash,
                    market_value=market_value,
                    total_equity=total_equity,
                    dividend_receivable=dividend_ledger.receivable,
                )
            )

            closing_signals = signals_by_date.get(trade_date, [])
            stress_budget = research_opening_orders.cash_stress_budget(
                cash, highest_close_equity, dividend_ledger.receivable,
            ) if research_opening_orders is not None else None
            if exit_symbol is not None:
                assert research_opening_orders is not None
                if quantities[exit_symbol] == 0:
                    active_cash_floor_exit = False
                elif active_cash_floor_exit:
                    closing_signals = []
                elif (
                    exit_symbol in daily_bars
                    and (
                        not stress_budget.fits(Decimal(0), market_value)
                        if stress_budget is not None
                        else cash < research_opening_orders.required_cash_reserve(
                            highest_close_equity,
                        )
                    )
                ):
                    active_cash_floor_exit = True
                    pending_exit = pending_targets.get(exit_symbol)
                    if pending_exit is not None and pending_exit[1] == 0:
                        unfilled_full_exit_signal_date = pending_exit[0]
                    if unfilled_full_exit_signal_date is not None:
                        cash_floor_exits.append(
                            CashFloorExit(trade_date, unfilled_full_exit_signal_date)
                        )
                        closing_signals = []
                    else:
                        cash_floor_exits.append(CashFloorExit(trade_date, trade_date))
                        closing_signals = [TargetWeightSignal(trade_date, exit_symbol, Decimal(0))]
            if research_opening_orders is not None and closing_signals:
                closing_signals = sorted(closing_signals, key=lambda signal: signal.symbol)
                replaced = {signal.symbol for signal in closing_signals}
                buy_cash = research_opening_orders.spendable_buy_cash(cash, highest_close_equity)
                unreserved_cash = buy_cash - sum(
                    frozen_orders[symbol].reserved_cash
                    for symbol in pending_targets if symbol not in replaced
                )
            for signal in closing_signals:
                previous = pending_targets.get(signal.symbol)
                retry_sell_only.discard(signal.symbol)
                if previous is not None and previous[2] > trade_date:
                    execution_events.append(BacktestExecutionEvent(
                        signal_date=previous[0],
                        trade_date=trade_date,
                        symbol=signal.symbol,
                        side="target",
                        target_weight=previous[1],
                        status="superseded",
                        reason=f"replaced by newer target signal from {trade_date.isoformat()}",
                        next_execution_date=None,
                    ))
                scheduled_date = self._next_execution_date(
                    symbol=signal.symbol,
                    signal_date=signal.signal_date,
                    calendars=calendars,
                )
                if scheduled_date is None:
                    continue
                if research_opening_orders is not None:
                    args = (
                        signal, scheduled_date, daily_bars.get(signal.symbol), total_equity,
                        quantities[signal.symbol], unreserved_cash,
                    )
                    tick = research_opening_orders.price_tick
                    if stress_budget is None:
                        frozen = self._freeze_opening_order(*args, price_tick=tick)
                    else:
                        frozen = self._freeze_opening_order(
                            *args, price_tick=tick, stress_budget=stress_budget,
                        )
                    frozen_orders[signal.symbol] = frozen
                    frozen_history.append(frozen)
                    unreserved_cash -= frozen.reserved_cash
                pending_targets[signal.symbol] = (
                    signal.signal_date,
                    signal.target_weight,
                    scheduled_date,
                )
            if research_observed_through is not None:
                closing_opening_orders[trade_date] = tuple(
                    PendingOpeningOrder(frozen_orders[symbol], pending_targets[symbol][2])
                    for symbol in sorted(pending_targets)
                    if frozen_orders[symbol].quantity_delta
                )

        final_equity = (
            equity_curve[-1].total_equity if equity_curve else self.initial_cash
        )
        return BacktestResult(
            initial_cash=self.initial_cash,
            final_equity=final_equity,
            total_return=final_equity / self.initial_cash - Decimal(1),
            trades=trades,
            positions=positions,
            equity_curve=equity_curve,
            execution_events=execution_events,
            research_dividends=tuple(dividend_ledger.accruals.values()),
            frozen_opening_orders=tuple(frozen_history),
            cash_floor_exits=tuple(cash_floor_exits),
            closing_opening_orders=closing_opening_orders,
        )

    def _freeze_opening_order(
        self,
        signal: TargetWeightSignal,
        execution_date: date,
        close_bar: Any,
        equity: Decimal,
        held: int,
        cash: Decimal,
        *,
        price_tick: Decimal,
        stress_budget: CashStressBudget | None = None,
    ) -> FrozenOpeningOrder:
        if signal.target_weight == 0:
            return FrozenOpeningOrder(
                signal.signal_date, execution_date, signal.symbol, -held, None, Decimal(0)
            )
        close = getattr(close_bar, "close", None)
        if (
            not _positive_decimal(close)
            or getattr(close_bar, "adjust_type", None) != "none"
            or getattr(close_bar, "is_suspended", False)
        ):
            raise ValueError(f"missing unadjusted tradable signal close: {signal.symbol}")
        delta = self._round_lot(equity * signal.target_weight / close) - held
        if delta <= 0:
            return FrozenOpeningOrder(
                signal.signal_date, execution_date, signal.symbol, delta, None, Decimal(0)
            )
        ceiling = (close * Decimal("1.10")).quantize(price_tick, rounding=ROUND_DOWN)
        if ceiling <= 0:
            raise ValueError(f"invalid opening buy ceiling: {signal.symbol}")
        fee_args = {
            "symbol": signal.symbol,
            "security_type": getattr(close_bar, "security_type", None),
            "trade_date": execution_date,
        }
        if stress_budget is not None:
            quantity, limit, reserve = self._cash_stress_buy(
                close, held, delta, ceiling, price_tick, stress_budget, fee_args,
            )
            return FrozenOpeningOrder(
                signal.signal_date, execution_date, signal.symbol, quantity, limit, reserve,
            )
        delta, quote = self._affordable_buy(
            desired_quantity=delta, reference_price=ceiling, cash=cash, **fee_args,
        )
        reserve = delta * quote.fill_price + quote.total_fee if quote is not None else Decimal(0)
        return FrozenOpeningOrder(
            signal.signal_date, execution_date, signal.symbol, delta, ceiling, reserve
        )

    def _cash_stress_buy(
        self, close: Decimal, held: int, desired: int, ceiling: Decimal, tick: Decimal,
        budget: CashStressBudget, fee_args: dict,
    ) -> tuple[int, Decimal | None, Decimal]:
        def quote(price: Decimal, quantity: int) -> FeeResult:
            return self.fee_model.apply(reference_price=price, quantity=quantity, side="buy",
                                        **fee_args)

        def reserve_at(price: Decimal, quantity: int) -> Decimal:
            fill = quote(price, quantity)
            return quantity * fill.fill_price + fill.total_fee

        # A buy is only considered if its limit could admit a fill at the known close.
        minimum = quote(close, self.lot_size).fill_price.quantize(tick, rounding=ROUND_CEILING)
        if minimum > ceiling:
            return 0, None, Decimal(0)
        low, high = 0, desired // self.lot_size
        while low < high:
            candidate = (low + high + 1) // 2
            quantity = candidate * self.lot_size
            if budget.fits(reserve_at(minimum, quantity), (held + quantity) * close):
                low = candidate
            else:
                high = candidate - 1
        quantity = low * self.lot_size
        if not quantity:
            return 0, None, Decimal(0)

        # Keep the largest valid protection price without ever rounding the budget up.
        low, high = int(minimum / tick), int(ceiling / tick)
        position_value = (held + quantity) * close
        while low < high:
            candidate = (low + high + 1) // 2
            if budget.fits(reserve_at(tick * candidate, quantity), position_value):
                low = candidate
            else:
                high = candidate - 1
        limit = tick * low
        return quantity, limit, reserve_at(limit, quantity)

    def _quote_frozen_opening_order(
        self,
        order: FrozenOpeningOrder,
        bar: Any,
        cash: Decimal,
        policy: ResearchOpeningOrderPolicy,
    ) -> tuple[FeeResult | None, str | None]:
        if not _positive_decimal(bar.open) or getattr(bar, "adjust_type", None) != "none":
            return None, "missing unadjusted positive opening quote"
        up, down = getattr(bar, "limit_up", None), getattr(bar, "limit_down", None)
        if any(limit is not None and not _positive_decimal(limit) for limit in (up, down)):
            return None, "invalid opening price limits"
        complete = _positive_decimal(down) and _positive_decimal(up) and down < up
        if up is not None and down is not None and not complete:
            return None, "invalid opening price limits"
        if policy.require_price_limits and not complete:
            return None, "missing or invalid opening price limits"
        quantity = abs(order.quantity_delta)
        is_buy = order.quantity_delta > 0
        quote = self.fee_model.apply(
            reference_price=bar.open, quantity=quantity, side="buy" if is_buy else "sell",
            symbol=order.symbol, security_type=getattr(bar, "security_type", None),
            trade_date=bar.trade_date,
        )
        if complete and not (down <= quote.fill_price <= up and down <= bar.open <= up):
            return None, "opening quote or modeled fill outside price limits"
        if order.buy_price_ceiling is not None and quote.fill_price > order.buy_price_ceiling:
            return None, "modeled fill exceeds frozen buy ceiling"
        cash_cost = quantity * quote.fill_price + quote.total_fee
        if is_buy and cash_cost > min(cash, order.reserved_cash):
            return None, "frozen buy exceeds auction cash or reserved cash"
        if not is_buy and quote.total_fee > cash + quantity * quote.fill_price:
            return None, "frozen sell proceeds and cash cannot cover fees"
        return quote, None

    def _apply_portfolio_constraints(
        self,
        *,
        executable: dict[str, tuple[date, Decimal, date]],
        daily_bars: dict[str, Any],
        opening_equity: Decimal,
        cash: Decimal,
        quantities: dict[str, int],
        last_close: dict[str, Decimal],
        industries: dict[str, str] | None = None,
    ) -> tuple[dict[str, tuple[date, Decimal, date]], dict[str, PortfolioTarget]]:
        """Re-weigh one execution day's targets through PortfolioBuilder.

        Held symbols not in the day's targets are passed with a zero
        requested weight so the builder sees the full book (and can scale the
        rest against the real total equity); held names missing both an
        execution-day bar and a last close cannot be valued and are skipped.
        """
        assets: list[PortfolioAsset] = []
        covered: set[str] = set()
        for symbol in sorted(set(executable) | {s for s, q in quantities.items() if q > 0}):
            bar = daily_bars.get(symbol)
            price = bar.open if bar is not None else last_close.get(symbol)
            if price is None or price <= 0:
                continue
            security_type, industry = self.security_profiles.get(symbol, ("stock", "unknown"))
            if industries is not None:
                security_type, industry = "stock", industries.get(symbol, "unknown")
            requested = (
                executable[symbol][1] if symbol in executable else Decimal()
            )
            assets.append(
                PortfolioAsset(
                    symbol=symbol,
                    security_type=security_type,
                    industry=industry,
                    price=price,
                    current_quantity=quantities.get(symbol, 0),
                    requested_weight=requested,
                    lot_size=self.lot_size,
                )
            )
            covered.add(symbol)
        if not assets:
            return executable, {}
        assert self.portfolio_builder is not None
        plan = self.portfolio_builder.build(
            assets=assets,
            cash=cash,
            constraints=self.portfolio_constraints,
        )
        targets = {target.symbol: target for target in plan.targets}
        constrained: dict[str, tuple[date, Decimal, date]] = {}
        for symbol, target in executable.items():
            if symbol not in covered or symbol not in targets:
                continue
            signal_date, _, scheduled = target
            # Keep the legacy weight for historical sizing and execution events.
            constrained[symbol] = (
                signal_date,
                targets[symbol].final_weight if opening_equity > 0 else Decimal(),
                scheduled,
            )
        return constrained, targets

    def _affordable_buy(
        self,
        *,
        desired_quantity: int,
        reference_price: Decimal,
        cash: Decimal,
        symbol: str,
        security_type: str | None,
        trade_date: date,
    ) -> tuple[int, FeeResult | None]:
        # Most buys fit at the largest whole lot. Only bisect if it is too
        # expensive. Keep the exact quote for this order and this price only.
        low, high = 0, desired_quantity // self.lot_size
        candidate = high
        best_quote = None
        while low < high:
            quantity = candidate * self.lot_size
            fee = self.fee_model.apply(
                reference_price=reference_price, quantity=quantity, side="buy",
                symbol=symbol, security_type=security_type, trade_date=trade_date,
            )
            if Decimal(quantity) * fee.fill_price + fee.total_fee <= cash:
                low = candidate
                best_quote = fee
            else:
                high = candidate - 1
            candidate = (low + high + 1) // 2
        return low * self.lot_size, best_quote

    def _round_lot(self, quantity: Decimal) -> int:
        return int(quantity) // self.lot_size * self.lot_size

    @staticmethod
    def _next_execution_date(
        *,
        symbol: str,
        signal_date: date,
        calendars: dict[str, tuple[date, ...]],
    ) -> date | None:
        available_dates = calendars[symbol]
        index = bisect_right(available_dates, signal_date)
        return available_dates[index] if index < len(available_dates) else None
