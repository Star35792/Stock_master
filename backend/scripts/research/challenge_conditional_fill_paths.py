"""Replay bounded fill alternatives for frozen stock signals, using daily bars."""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Iterator, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import date
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace

import duckdb

from app.backtest import build_fee_model
from app.config.settings import settings
from app.repositories.research_read import WarmResearchReadRepository
from scripts.research.challenge_conditional_portfolio_drawdown import (
    CENT,
    MAX_DRAWDOWN,
    Position,
    pending_buy_envelope,
    price_step,
)

D = Decimal
INITIAL_CASH = D("100000")
BUY_BUDGET = D("5000")
LOT = 100
VALID_OPENS = 3
HOLD_SESSIONS = 5
FEES = build_fee_model(fee_model_version="a_share_cost_v2", slippage_bps=D(0))
THROUGH = date(2026, 10, 19)


@dataclass(frozen=True)
class Plan:
    symbol: str
    limit: Decimal
    valid_opens: int = VALID_OPENS
    maximum_shares: int | None = None

    def __post_init__(self) -> None:
        if type(self.valid_opens) is not int or not 1 <= self.valid_opens <= VALID_OPENS:
            raise ValueError("buy plan must have one to three valid openings")
        shares = self.maximum_shares
        if shares is not None and (type(shares) is not int or shares < LOT or shares % LOT):
            raise ValueError("buy limit size must be a positive whole lot")


@dataclass(frozen=True)
class Holding:
    symbol: str
    quantity: int
    acquired: int


@dataclass(frozen=True)
class Order:
    side: str
    symbol: str
    shares: int
    limit: Decimal
    expires: int | None


@dataclass(frozen=True)
class Attempt:
    day: date
    order: Order
    fill_quantity: int
    price: Decimal | None
    fee: Decimal
    status: str
    cash: Decimal
    shares_after: tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class SecondBuySnapshot:
    held: Position
    held_age: int
    candidate: Position
    limit: Decimal
    cash: Decimal
    peak_ceiling: Decimal
    drawdown_ceiling: Decimal
    decision_date: date
    maximum_valid_opens: int = VALID_OPENS


@dataclass(frozen=True)
class SecondBuyDecision:
    reason: str
    ceiling: Decimal | None = None
    reserve: Decimal | None = None
    valid_opens: int = 0


@dataclass(frozen=True)
class SecondBuyReview:
    day: date
    previous_day: date
    symbol: str
    held_age: int
    limit: Decimal
    reference_close: Decimal | None
    cash: Decimal
    peak_ceiling: Decimal
    historical_drawdown: Decimal
    decision: SecondBuyDecision


SecondBuyEvaluator = Callable[[SecondBuySnapshot], SecondBuyDecision]


@dataclass(frozen=True)
class Account:
    cash: Decimal = INITIAL_CASH
    holdings: tuple[Holding, ...] = ()
    pending: Order | None = None
    next_candidate: int = 0
    attempts: tuple[Attempt, ...] = ()
    equity: Decimal = INITIAL_CASH
    peak: Decimal = INITIAL_CASH
    drawdown: Decimal = D(0)
    peak_ceiling: Decimal = INITIAL_CASH
    drawdown_ceiling: Decimal = D(0)
    maximum_positions: int = 0
    second_buy_reviews: tuple[SecondBuyReview, ...] = ()


@dataclass(frozen=True)
class Tape:
    review: date
    days: tuple[date, ...]
    bars: Mapping[tuple[str, date], SimpleNamespace]


def _fee(order: Order, day: date, price: Decimal, shares: int) -> Decimal:
    return FEES.apply(reference_price=price, quantity=shares, side=order.side,
                      symbol=order.symbol, trade_date=day, security_type="stock").total_fee


def one_lot_buy_reserve(symbol: str, target: date, limit: Decimal) -> Decimal:
    order = Order("buy", symbol, LOT, limit, None)
    return LOT * limit + _fee(order, target, limit, LOT)


def _select_order(
    tape: Tape, plans: tuple[Plan, ...], state: Account, index: int, refusals: int | None,
) -> tuple[Order | None, int]:
    prior = tape.days[index - 1] if index else tape.review
    due = next((p for p in state.holdings if index - p.acquired >= HOLD_SESSIONS), None)
    if state.pending and state.pending.side == "sell":
        due = next(p for p in state.holdings if p.symbol == state.pending.symbol)
    elif state.pending:
        return state.pending, state.next_candidate
    if due:
        floor = price_step(due.symbol, tape.bars[due.symbol, prior].close, rising=False)
        return Order("sell", due.symbol, due.quantity, floor, None), state.next_candidate
    for j in range(state.next_candidate, len(plans)):
        plan = plans[j]
        budget = min(state.cash, BUY_BUDGET)
        shares = int(budget // plan.limit) // LOT * LOT
        if plan.maximum_shares is not None:
            shares = min(shares, plan.maximum_shares)
        while shares:
            order = Order("buy", plan.symbol, shares, plan.limit, index + plan.valid_opens - 1)
            reserved = shares * plan.limit + _fee(order, tape.days[index], plan.limit, shares)
            if reserved <= budget and (refusals is None or _inside_risk_budget(
                tape, prior, state, order, reserved, refusals, buy_valid_opens=plan.valid_opens,
            )):
                return order, j + 1
            shares -= LOT
    return None, len(plans)


def _inside_risk_budget(
    tape: Tape, prior: date, state: Account, order: Order, reserved: Decimal, refusals: int,
    *, buy_valid_opens: int = VALID_OPENS,
) -> bool:
    holdings = tuple(Position(p.symbol, p.quantity, tape.bars[p.symbol, prior].close)
                     for p in state.holdings)
    pending = Position(order.symbol, order.shares,
                       max(order.limit, tape.bars[order.symbol, prior].close))
    # A separate sale for every lot can each incur a minimum fee.
    sale_lots = (order.shares + sum(p.quantity for p in state.holdings)) // LOT
    return pending_buy_envelope(
        holdings, pending, cash=state.cash, peak=state.peak_ceiling, reserved_cash=reserved,
        wait=buy_valid_opens + HOLD_SESSIONS - 1, refusals=refusals,
        exit_cash_debit_cap=D("5.01") * sale_lots,
    ).drawdown_ceiling < MAX_DRAWDOWN


def _select_with_second_buy(
    tape: Tape, plans: tuple[Plan, ...], state: Account, index: int, refusals: int | None,
    evaluator: SecondBuyEvaluator,
) -> tuple[Order | None, int, tuple[SecondBuyReview, ...]]:
    if not state.holdings:
        if state.pending is None and state.drawdown_ceiling >= MAX_DRAWDOWN:
            return None, state.next_candidate, ()
        order, next_candidate = _select_order(tape, plans, state, index, refusals)
        return order, next_candidate, ()

    protected_order, _ = _select_order(tape, (), state, index, refusals)
    if protected_order is not None or len(state.holdings) != 1:
        return protected_order, state.next_candidate, ()
    held = state.holdings[0]
    held_age = index - 1 - held.acquired
    previous_day = tape.days[index - 1] if index else tape.review
    today = tape.days[index]
    held_close = _known_close(tape, held.symbol, previous_day)
    reviews = []
    for j in range(state.next_candidate, len(plans)):
        plan = plans[j]
        close = _known_close(tape, plan.symbol, previous_day)
        if held_close is None or close is None:
            decision = SecondBuyDecision("prior_close_unverified")
        elif plan.symbol == held.symbol:
            decision = SecondBuyDecision("already_held")
        else:
            decision = evaluator(SecondBuySnapshot(
                Position(held.symbol, held.quantity, held_close), held_age,
                Position(plan.symbol, LOT, close), plan.limit, state.cash,
                state.peak_ceiling, state.drawdown_ceiling, today, plan.valid_opens,
            ))
        reviews.append(SecondBuyReview(today, previous_day, plan.symbol, held_age,
                                       plan.limit, close, state.cash, state.peak_ceiling,
                                       state.drawdown_ceiling, decision))
        valid = decision.valid_opens
        if valid:
            if type(valid) is not int or not 1 <= valid <= plan.valid_opens:
                raise ValueError("invalid second-buy validity")
            bound = decision.ceiling
            if bound is None or not bound.is_finite() or not 0 <= bound < MAX_DRAWDOWN:
                raise ValueError("invalid second-buy risk bound")
            order = Order("buy", plan.symbol, LOT, plan.limit, index + valid - 1)
            required = LOT * plan.limit + _fee(order, today, plan.limit, LOT)
            if decision.reserve != required or required > min(state.cash, BUY_BUDGET):
                raise ValueError("invalid second-buy cash reserve")
            return order, j + 1, tuple(reviews)
    # A skipped quote or a young holding can become eligible on a later opening.
    return None, state.next_candidate, tuple(reviews)


def _known_close(tape: Tape, symbol: str, day: date) -> Decimal | None:
    bar = tape.bars.get((symbol, day))
    if (bar is None or getattr(bar, "is_suspended", None) is not False
            or (getattr(bar, "special_treatment_status", None) or "").strip().lower()
            not in {"normal", "none"}):
        return None
    close = bar.close
    if not isinstance(close, Decimal) or not close.is_finite() or close < CENT or close % CENT:
        return None
    return close


def _fill_price(order: Order, bar: SimpleNamespace | None) -> tuple[Decimal | None, str]:
    if (
        bar is None
        or bar.is_suspended
        or (bar.special_treatment_status or "").strip().lower() not in {"normal", "none"}
        or not bar.limit_down
        or not bar.limit_up
        or bar.limit_down >= bar.limit_up
    ):
        return None, "status_or_band_unverified"
    if not (bar.limit_down <= bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close)
            <= bar.high <= bar.limit_up and bar.limit_down <= order.limit <= bar.limit_up):
        return None, "outside_price_band"
    if order.side == "buy":
        if bar.low > order.limit:
            return None, "not_reached"
        if bar.low == bar.limit_up:
            return None, "buy_locked_limit_up"
        return min(order.limit, bar.high), "quantity_unknown"
    if bar.open <= bar.limit_down or bar.open < order.limit:
        return None, "sell_open_blocked"
    return bar.open, "quantity_unknown"


def _marks(tape: Tape, index: int, cash: Decimal,
           holdings: tuple[Holding, ...]) -> tuple[Decimal, Decimal, Decimal]:
    day = tape.days[index]
    equity = low = high = cash
    for position in holdings:
        bar = tape.bars.get((position.symbol, day))
        if bar is None or not 0 < bar.low <= bar.close <= bar.high:
            raise ValueError(f"cannot value {position.symbol} on {day}")
        equity += position.quantity * bar.close
        low += position.quantity * bar.low
        high += position.quantity * bar.high
    return equity, low, high


def _mark(tape: Tape, index: int, state: Account, *, before: Account | None = None) -> Account:
    equity, low, high = _marks(tape, index, state.cash, state.holdings)
    if before is not None:
        _, before_low, before_high = _marks(tape, index, before.cash, before.holdings)
        low, high = min(low, before_low), max(high, before_high)
    peak = max(state.peak, equity)
    peak_ceiling = max(state.peak_ceiling, high)
    return replace(state, equity=equity, peak=peak,
                   drawdown=max(state.drawdown, 1 - equity / peak),
                   peak_ceiling=peak_ceiling,
                   drawdown_ceiling=max(state.drawdown_ceiling, 1 - low / peak_ceiling),
                   maximum_positions=max(state.maximum_positions, len(state.holdings)))


def _advance(
    tape: Tape, plans: tuple[Plan, ...], state: Account, index: int, refusals: int | None,
    *, second_buy: SecondBuyEvaluator | None = None,
) -> Iterator[Account]:
    if second_buy is None:
        order, next_candidate = _select_order(tape, plans, state, index, refusals)
        state = replace(state, next_candidate=next_candidate)
    else:
        order, next_candidate, reviews = _select_with_second_buy(
            tape, plans, state, index, refusals, second_buy,
        )
        state = replace(state, next_candidate=next_candidate,
                        second_buy_reviews=(*state.second_buy_reviews, *reviews))
    if order is None:
        yield _mark(tape, index, state)
        return
    day = tape.days[index]
    bar = tape.bars.get((order.symbol, day))
    price, reason = _fill_price(order, bar)
    max_quantity = 0
    if price is not None:
        assert bar is not None
        if bar.volume is None or bar.volume < LOT:
            reason = "insufficient_or_unknown_session_volume"
        else:
            # Total tape volume caps a scenario but says nothing about queue fills.
            max_quantity = min(order.shares, int(bar.volume))
    quantities = range(0, max_quantity + 1, LOT)
    for quantity in quantities:
        cash, holdings = state.cash, state.holdings
        fee = _fee(order, day, price, quantity) if quantity and price is not None else D(0)
        status = reason
        pending = order
        if quantity:
            assert price is not None
            remainder = order.shares - quantity
            if order.side == "buy":
                cash -= price * quantity + fee
                holdings = (*holdings, Holding(order.symbol, quantity, index))
                status = "partial_buy_cancelled_remainder" if remainder else "filled"
                pending = None
            else:
                cash += price * quantity - fee
                holdings = tuple(replace(p, quantity=remainder) if p.symbol == order.symbol else p
                                 for p in holdings if p.symbol != order.symbol or remainder)
                status = "partial_sell_remaining" if remainder else "filled"
                pending = replace(order, shares=remainder) if remainder else None
        elif order.expires == index:
            pending = None
            status += "_expired"
        if cash < 0:
            raise ValueError("frozen order exceeded available cash")
        attempt = Attempt(day, order, quantity, price if quantity else None, fee, status, cash,
                          tuple((p.symbol, p.quantity) for p in holdings))
        child = replace(state, cash=cash, holdings=holdings, pending=pending,
                        attempts=(*state.attempts, attempt))
        yield _mark(tape, index, child, before=state if quantity else None)


def replay(
    tape: Tape, plans: tuple[Plan, ...], *, refusals: int | None = None,
    second_buy: SecondBuyEvaluator | None = None,
) -> Iterator[Account]:
    if not 1 <= len(plans) <= 4 or len({p.symbol for p in plans}) != len(plans):
        raise ValueError("use one to four distinct frozen buy plans")
    if any(not p.limit.is_finite() or p.limit < CENT or p.limit % CENT for p in plans):
        raise ValueError("expected positive limits in whole cents")
    if refusals is not None and (type(refusals) is not int or not 0 <= refusals <= 30):
        raise ValueError("expected a refusal budget of zero to thirty openings")
    if len(tape.days) > 12 or tape.days != tuple(sorted(set(tape.days))) or any(
        day <= tape.review for day in tape.days
    ):
        raise ValueError("expected at most twelve distinct dates after the review, in order")
    if second_buy is not None:
        if refusals is None:
            raise ValueError("an opt-in second-buy evaluator requires a first-buy stress check")
        plans = tuple(replace(plan, maximum_shares=LOT) for plan in plans)

    def walk(index: int, state: Account) -> Iterator[Account]:
        if index == len(tape.days):
            yield state
            return
        for child in _advance(tape, plans, state, index, refusals, second_buy=second_buy):
            yield from walk(index + 1, child)

    yield from walk(0, Account())


def summarize(tape: Tape, plans: tuple[Plan, ...], *, refusals: int | None = None) -> dict:
    worst = best = adverse = intraday = None
    total = losing = flat = open_positions = partial_fills = maximum_positions = 0
    for state in replay(tape, plans, refusals=refusals):
        total += 1
        losing += state.equity < INITIAL_CASH
        flat += state.equity == INITIAL_CASH
        open_positions += bool(state.holdings)
        partial_fills += any(0 < a.fill_quantity < a.order.shares for a in state.attempts)
        maximum_positions = max(maximum_positions, state.maximum_positions)
        if worst is None or state.equity < worst.equity:
            worst = state
        if best is None or state.equity > best.equity:
            best = state
        if adverse is None or state.drawdown > adverse.drawdown:
            adverse = state
        if intraday is None or state.drawdown_ceiling > intraday.drawdown_ceiling:
            intraday = state
    legacy_paths = {"worst_equity_path": asdict(worst), "best_equity_path": asdict(best),
                    "worst_drawdown_path": asdict(adverse),
                    "worst_intraday_ceiling_path": asdict(intraday)}
    for path in legacy_paths.values():
        path.pop("second_buy_reviews")
    return {"paths": total, "loss_paths": losing, "flat_paths": flat,
            "unfinished_positions": open_positions, "paths_with_partial_fills": partial_fills,
            "maximum_positions": maximum_positions, **legacy_paths}


# Frozen limit inputs from the previous two-factor and valuation diagnostic.
CASES = {
    date(2026, 9, 23): (
        ("601298.SH", "9.59", "9.69", "9.59"), ("601998.SH", "8.95", "9.05", "8.95"),
        ("600803.SH", "18.39", "18.58", "11.35"), ("605008.SH", "14.10", "14.25", None),
    ),
    date(2026, 9, 24): (
        ("601298.SH", "9.65", "9.75", "9.65"), ("600886.SH", "14.30", "14.86", "12.46"),
        ("600377.SH", "12.58", "12.77", "12.37"), ("601328.SH", "7.48", "7.56", "7.48"),
    ),
}


def read_tape(repo: WarmResearchReadRepository, review: date, symbols: list[str]) -> Tape:
    key = dict(symbols=symbols, start_date=review, end_date=THROUGH)
    calendar = repo.load_execution_calendar(**key)
    dates = {tuple(day for day in calendar[s] if day > review) for s in symbols}
    if len(dates) != 1 or not next(iter(dates)):
        raise ValueError("scenario requires a common nonempty trading calendar")
    if repo.list_corporate_actions(**key):
        raise ValueError("company event in frozen symbol set; cash and share accounting required")
    rows = repo.list_daily_bars(**key, adjust_type="none", enrich_price_limits=False)
    return Tape(review, dates.pop(), {(r.symbol, r.trade_date): r for r in rows})


VARIANTS = {
    "technical": (1, None), "close": (2, None), "valuation": (3, None),
    "technical_risk_30": (1, 30), "valuation_risk_30": (3, 30),
}
ATTEMPT_LABELS = {
    "filled": "足额成交", "not_reached": "未触价",
    "status_or_band_unverified": "状态或价带缺证据", "outside_price_band": "超出价带",
    "buy_locked_limit_up": "涨停封板", "sell_open_blocked": "开盘卖出受阻",
    "quantity_unknown": "触价但本路径零成交",
    "insufficient_or_unknown_session_volume": "全日成交量不足一手或缺失",
    "partial_buy_cancelled_remainder": "部分买入，余量取消",
    "partial_sell_remaining": "部分卖出，余量留待下一开盘",
}


def _plans(rows: tuple, column: int) -> tuple[Plan, ...]:
    return tuple(Plan(row[0], D(row[column])) for row in rows if row[column])


def _markdown_ledger(tape: Tape, state: Account) -> list[str]:
    table = [
        "| 日期 | 证券 | 方向 | 限价 | 申报股数 | 成交股数 | 成交价 | 费用 | 结果 |"
        " 收盘现金 | 收盘持仓（股数 × 收盘价） | 收盘净值 | 当日回撤 |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | --- |"
        " ---: | --- | ---: | ---: |",
        f"| {tape.review} | — | — | — | — | 0 | — | 0 | 信号冻结 |"
        f" {INITIAL_CASH:.2f} | 空仓 | {INITIAL_CASH:.2f} | 0.00% |",
    ]
    attempts = {attempt.day: attempt for attempt in state.attempts}
    cash = peak = INITIAL_CASH
    positions: tuple[tuple[str, int], ...] = ()
    for day in tape.days:
        attempt = attempts.get(day)
        if attempt is None:
            execution = ("—", "—", "—", "—", "0", "—", "0", "无活动委托")
        else:
            order = attempt.order
            reason = ATTEMPT_LABELS[attempt.status.removesuffix("_expired")]
            if attempt.status.endswith("_expired"):
                reason += "，到期取消"
            execution = (
                order.symbol, {"buy": "买入", "sell": "卖出"}[order.side], f"{order.limit:.2f}",
                str(order.shares), str(attempt.fill_quantity),
                f"{attempt.price:.2f}" if attempt.price is not None else "—",
                format(attempt.fee, "f"), reason,
            )
            cash, positions = attempt.cash, attempt.shares_after
        priced = [(symbol, shares, tape.bars[symbol, day].close) for symbol, shares in positions]
        holdings = "、".join(f"{symbol} {shares} × {price:.2f}" for symbol, shares, price in priced)
        equity = cash + sum(shares * price for _, shares, price in priced)
        peak = max(peak, equity)
        account = (f"{cash:.2f}", holdings or "空仓", f"{equity:.2f}", f"{1 - equity / peak:.2%}")
        table.append("| " + " | ".join((str(day), *execution, *account)) + " |")
    return table


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--require-reported-evidence", action="store_true",
                        help="拒绝缺逐证券逐日原始价带与状态血缘的窗口")
    parser.add_argument("--ledger", nargs=3, metavar=("信号日", "方案", "路径编号"),
                        help="以 Markdown 表格输出指定历史情景的完整逐日账本")
    args = parser.parse_args(argv)
    cases = CASES
    if args.ledger:
        try:
            review = date.fromisoformat(args.ledger[0])
            variant, path_index = args.ledger[1], int(args.ledger[2])
        except ValueError:
            parser.error("账本信号日应为 YYYY-MM-DD，路径编号应为正整数")
        if review not in CASES or variant not in VARIANTS or path_index < 1:
            parser.error(f"需要已冻结信号日、方案 {', '.join(VARIANTS)} 和从 1 起的路径编号")
        cases = {review: CASES[review]}
    output = {}
    with duckdb.connect(settings.metadata_db_path, read_only=True) as db:
        repo = WarmResearchReadRepository(db)
        for day, rows in cases.items():
            symbols = [row[0] for row in rows]
            tape = read_tape(repo, day, symbols)
            reported = repo.reported_execution_keys(start_date=day, end_date=THROUGH,
                                                    symbols=symbols)
            required = {(symbol, session) for symbol in symbols for session in tape.days}
            missing = sorted(required - reported, key=lambda entry: (entry[1], entry[0]))
            evidence = {"status": "incomplete" if missing else "reported_fields_match",
                        "expected": len(required), "matched": len(required & reported),
                        "first_missing": missing[0] if missing else None}
            blocked = bool(args.require_reported_evidence and missing)
            serial = [] if blocked else [vars(tape.bars[key]) for key in sorted(tape.bars)]
            stamp = sha256(json.dumps(serial, sort_keys=True, default=str).encode()).hexdigest()
            if args.ledger:
                status = "证据不足，未运行" if blocked else "历史模拟情景"
                gap = f"{missing[0][0]} {missing[0][1]}" if missing else "—"
                column, refusals = VARIANTS[variant]
                table = [
                    "| 信号日 | 方案 | 路径 | 状态 | 原始执行证据 | 首个缺口 |",
                    "| --- | --- | ---: | --- | --- | --- |",
                    f"| {day} | {variant} | {path_index} | {status} |"
                    f" {evidence['matched']}/{evidence['expected']} | {gap} |",
                ]
                if not blocked:
                    plans = _plans(rows, column)
                    paths = replay(tape, plans, refusals=refusals)
                    path = next((state for number, state in enumerate(paths, 1)
                                 if number == path_index), None)
                    if path is None:
                        parser.error("该方案没有此路径编号")
                    table.extend([
                        "",
                        "| 该路径期末净值 | 收盘最大回撤 | 盘中回撤包络 | 行情摘要 SHA-256 |",
                        "| ---: | ---: | ---: | --- |",
                        f"| {path.equity:.2f} | {path.drawdown:.2%} |"
                        f" {path.drawdown_ceiling:.2%} | `{stamp}` |",
                        "",
                        "| 冻结次序 | 证券 | 方案买入限价 |",
                        "| ---: | --- | ---: |",
                        *(f"| {rank} | {symbol} | {rest[column - 1] or '未纳入'} |"
                          for rank, (symbol, *rest) in enumerate(rows, 1)),
                        "", *_markdown_ledger(tape, path),
                    ])
                print("\n".join(table))
                return
            if blocked:
                output[day.isoformat()] = {"status": "blocked_reported_evidence",
                                           "execution_evidence": evidence}
                continue
            results = {
                name: summarize(tape, _plans(rows, column), refusals=refusals)
                for name, (column, refusals) in VARIANTS.items()
            }
            output[day.isoformat()] = {"status": "historical_scenarios_only",
                                       "execution_evidence": evidence,
                                       "tape_sha256": stamp, "results": results}
    print(json.dumps(output, indent=2, default=str))


if __name__ == "__main__":
    main()
