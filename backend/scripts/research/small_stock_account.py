"""One isolated cash account with board, lot and commission diagnostics. No broker orders."""

from collections import Counter
from copy import copy, deepcopy
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal as D
from statistics import mean, median

from app.backtest import DailyEventBacktestEngine
from app.backtest.fees import FeeResult
from app.backtest.performance import BacktestPerformanceAnalyzer
from app.backtest.stock_scenario import (
    StockExecutionStress,
    StockReplayScenario,
    UnsettledStockAction,
)
from app.market.stock_board import StockBoard, stock_board
from app.portfolio import PortfolioConstraints
from scripts.research import replay_dynamic_stock_pool as replay
from scripts.research.stock_status_audit import StatusAudit

CASH = D("50000")
RATE = D("0.00015")
MINIMUM = D("5")
CENT = D("0.01")
LOT = 100
SETTINGS = dict(
    cash_reserve_rate=D("0.05"), max_symbol_weight=D("0.20"), max_industry_weight=D("0.40"),
)
SCENARIOS = ("base", "stress", "unbundled", "stored")
MAIN = {StockBoard.SH_MAIN, StockBoard.SZ_MAIN}
SUPPORTED = MAIN | {StockBoard.CHINEXT, StockBoard.STAR}


def main_board(symbol):
    return stock_board(symbol) in MAIN


@dataclass(frozen=True)
class Costs:
    """Assume brokerage includes exchange and regulatory fees unless explicitly separated."""

    scenario: str
    version = "research_small_stock_costs_v1"
    name = "research_small_stock_costs"

    def __post_init__(self):
        if self.scenario not in SCENARIOS:
            raise ValueError("unexpected fee scenario")

    @property
    def bps(self):
        return D(10 if self.scenario == "stress" else 2)

    @property
    def dividend_tax(self):
        return D("0.20") if self.scenario == "stress" else D()

    def apply(self, *, reference_price, quantity, side, symbol, security_type, trade_date):
        if (
            not symbol or stock_board(symbol) not in SUPPORTED or security_type != "stock"
            or side not in ("buy", "sell") or not isinstance(trade_date, date)
            or not date(2017, 11, 20) <= trade_date <= date(2026, 12, 25)
            or type(quantity) is not int or quantity <= 0 or not isinstance(reference_price, D)
            or not reference_price.is_finite() or reference_price <= 0
        ):
            raise ValueError("unsupported fill for small stock account")
        rate = self.bps / 10000
        price = reference_price * (1 + rate if side == "buy" else 1 - rate)
        amount = price * quantity

        def charge(fraction):
            return (amount * D(fraction)).quantize(CENT, ROUND_HALF_UP)

        modern = trade_date >= date(2023, 8, 28)
        separate = self.scenario in ("unbundled", "stress")
        return FeeResult(
            fill_price=price, commission=max(charge(RATE), MINIMUM),
            stamp_duty=charge("0.0005" if modern else "0.001") if side == "sell" else D(),
            transfer_fee=charge("0.00001" if trade_date >= date(2022, 4, 29) else "0.00002"),
            exchange_fee=(
                charge("0.0000341" if modern else "0.0000487") + charge("0.00002")
                if separate else D()
            ),
            slippage_cost=abs(price-reference_price)*quantity,
        )


class Account(DailyEventBacktestEngine):
    """Observe actual opening plans before order rejections. Never size from tomorrow's close."""

    def __init__(self, costs, policy):
        super().__init__(
            initial_cash=CASH, lot_size=LOT, fee_model=costs, tradability_policy=policy,
            portfolio_constraints=PortfolioConstraints(**SETTINGS),
        )
        self.plans = {}

    def _apply_portfolio_constraints(self, **kwargs):
        constrained, targets = super()._apply_portfolio_constraints(**kwargs)
        for symbol, (day, weight, scheduled) in kwargs["executable"].items():
            key = (day, symbol)
            if weight <= 0 or key in self.plans:
                continue
            plan = targets[symbol]
            self.plans[key] = dict(
                opened=scheduled, positive=plan.target_quantity > 0,
                held=plan.current_quantity > 0, requested=plan.order_quantity,
                constrained=plan.constrained_weight, reasons=plan.reasons,
            )
        return constrained, targets


def drawdown_path(points, capital):
    levels = [capital, *(p.total_equity for p in points)]
    top, peak, trough, loss = 0, 0, 0, D()
    for i, value in enumerate(levels):
        if value >= levels[top]:
            top = i
        pullback = value / levels[top] - 1
        if pullback < loss:
            peak, trough, loss = top, i, pullback
    recovery = next(
        (i for i in range(trough+1, len(levels)) if levels[i] >= levels[peak]), None,
    ) if trough else None
    return dict(
        drawdown=loss, peak=points[peak-1].trade_date if peak else None,
        trough=points[trough-1].trade_date if trough else None,
        peak_equity=levels[peak], trough_equity=levels[trough],
        peak_loss=levels[peak]-levels[trough], decline_sessions=trough-peak,
        recovery=points[recovery-1].trade_date if recovery else None,
        recovery_sessions=recovery-trough if recovery else None,
        unresolved_sessions=len(points)-trough if trough and recovery is None else 0,
    )


def cost_summary(trades, costs):
    parts = Counter(dict.fromkeys((
        "commission", "stamp_duty", "transfer_fee", "exchange_fee", "slippage_cost", "notional",
    ), D()), buy=0, sell=0, minimum_count=0)
    amounts = []
    for t in trades:
        quote = costs.apply(
            reference_price=t.reference_price, quantity=t.quantity, side=t.side, symbol=t.symbol,
            security_type="stock", trade_date=t.trade_date,
        )
        if (
            t.trade_date <= t.signal_date or t.fill_price != quote.fill_price
            or t.commission != quote.total_fee or t.cash_after < 0
            or (t.side == "buy" and t.quantity % LOT)
        ):
            raise ValueError("inconsistent cash, fees, timing or lots")
        for field in ("commission", "stamp_duty", "transfer_fee", "exchange_fee", "slippage_cost"):
            parts[field] += getattr(quote, field)
        parts["minimum_count"] += quote.commission == MINIMUM
        parts["notional"] += t.quantity * t.fill_price
        parts[t.side] += 1
        amounts.append(t.quantity * t.fill_price)
    parts["fees"] = sum((t.commission for t in trades), D())
    parts["friction"] = parts["fees"] + parts["slippage_cost"]
    return dict(parts, median_ticket=median(amounts) if amounts else None)


def plan_counts(plans, allocations, result):
    fills = {(t.signal_date, t.symbol): t.side for t in result.trades}
    if len(fills) != len(result.trades):
        raise ValueError("multiple fills per stock instruction")
    failed = {
        (e.signal_date, e.symbol) for e in result.execution_events
        if e.status in {"blocked_final", "retry_scheduled"}
    }
    outcomes = Counter()
    for key in allocations:
        plan = plans.get(key)
        if key in fills:
            if not plan:
                raise ValueError("positive target filled without plan")
            reason = fills[key]
        elif not plan:
            reason = "no_open"
        elif key in failed:
            reason = "unfilled_after_block"
        elif not plan["positive"] and not plan["held"]:
            reason = "sub_lot" if plan["constrained"] > 0 else "no_budget"
        elif not plan["requested"]:
            reason = "held_no_change"
        else:
            reason = "other_unfilled"
        outcomes[reason] += 1
    return outcomes


def measure(account, result, signals, sessions, inputs, policy):
    points = result.equity_curve
    if (
        [p.trade_date for p in points] != sessions or result.initial_cash != CASH
        or any(p.cash < 0 or p.total_equity != p.market_value + p.cash for p in points)
    ):
        raise ValueError("incomplete account or incorrect capital")
    equity = [p.total_equity for p in points]
    perf = BacktestPerformanceAnalyzer().analyze_equity(initial_cash=CASH, equities=equity)
    path = drawdown_path(points, CASH)
    if abs(path["drawdown"] - perf.maximum_drawdown) > D("1e-24"):
        raise ValueError("incorrect peak or trough")
    eod = {p.trade_date: p.total_equity for p in points}
    held = {(p.symbol, p.trade_date): p for p in result.positions}
    sizes = Counter(p.trade_date for p in result.positions)
    exposure = [p.market_value/p.total_equity for p in points]
    costs = cost_summary(result.trades, account.fee_model)
    allocations = [(s.signal_date, s.symbol) for s in signals if s.target_weight > 0]
    if len(set(allocations)) != len(allocations) or not account.plans.keys() <= set(allocations):
        raise ValueError("unknown or duplicate positive targets")
    plans = account.plans
    at_close = sum((s, plan["opened"]) in held for (_, s), plan in plans.items())
    audit = policy.report(inputs.quotes, None, result)
    return dict(
        **path, total=perf.total_return, annual=perf.annualized_return,
        pnl=result.final_equity-CASH, final=result.final_equity,
        traded_sessions=len({t.trade_date for t in result.trades}),
        positive_targets=len(allocations), assessed=len(plans),
        rounded_zero=sum(not p["positive"] for p in plans.values()),
        target_held_at_close=at_close, no_open=len(allocations)-len(plans),
        outcomes=plan_counts(plans, allocations, result),
        average_names=D(sum(sizes.values())) / len(sessions),
        max_names=max(sizes.values(), default=0),
        invested_days=len(sizes), exposure=mean(exposure), maximum_exposure=max(exposure),
        max_name=max((p.market_value/eod[p.trade_date] for p in held.values()), default=D()),
        costs=costs, trades=len(result.trades), turnover=costs["notional"]/mean(equity),
        terminal_market_value=points[-1].market_value,
        origins=audit["fill_band_origins"],
        blocked_attempts=audit["blocked_attempts"],
        signals_sha256=replay.digest(signals), trades_sha256=replay.digest(result.trades),
        events_sha256=replay.digest(result.execution_events), equity_sha256=replay.digest(equity),
        audit_sha256=replay.digest(audit), plans_sha256=replay.digest(sorted(plans.items())),
    )


def inputs_for(con, signals, sessions):
    if any(stock_board(s.symbol) not in SUPPORTED for s in signals):
        raise ValueError("non-A-share target in research account")
    inputs = replay.market_inputs(
        con, signals, sessions, exclude_suspended=True, defer_action_checks=True,
        audit_slippage_bps=D(2),
    )
    if not isinstance(inputs.audit, StatusAudit) or inputs.audit.provisional_keys:
        raise ValueError("strict dated status control required")
    inferred = inputs.audit.with_adjacent_closes(inputs.quotes, inputs.events, sessions)
    return inputs, inferred


def simulate(con, signals, sessions, market, scenario, *, account_class=Account):
    costs = Costs(scenario)
    inputs, inferred = market
    policy = copy(inputs.audit if scenario == "stored" else inferred)
    policy.evidence = deepcopy(policy.evidence)
    policy.slippage = costs.bps/10000
    if policy.provisional_keys:
        raise ValueError("provisional status is not supported")
    account = account_class(costs, policy)
    scenario_policy = StockReplayScenario(
        inputs.events, inputs.industries, costs.dividend_tax, use_plan_quantities=True,
        stress=StockExecutionStress(star_minimum=True),
    )
    try:
        result = account.run(
            bars=[*inputs.quotes.values(), *inputs.marks.values()],
            signals=signals, execution_calendar=inputs.calendar, stock_scenario=scenario_policy,
        )
        replay.verify_execution(con, result, inputs.marks, inputs.events, inputs.suspended_days)
        remaining = {(p.symbol, p.trade_date): p.quantity for p in result.positions}
        for trade in result.trades:
            key = trade.symbol, trade.trade_date
            if key in inputs.suspended_days or key in inputs.marks:
                raise ValueError("fill on unavailable session")
            if (
                trade.side == "sell" and trade.quantity % LOT and remaining.get(key, 0) % LOT
                and stock_board(trade.symbol) != StockBoard.STAR
            ):
                raise UnsettledStockAction("unverified partial odd-lot sale")
    except (UnsettledStockAction, replay.UnresolvedStockMark) as exc:
        return dict(blocked=str(exc), signals_sha256=replay.digest(signals)), None
    row = measure(account, result, signals, sessions, inputs, policy)
    if not result.trades:
        row["blocked"] = "no fills"
        for k in ("total", "annual", "drawdown", "pnl", "final"):
            del row[k]
        return row, None
    return row, result
