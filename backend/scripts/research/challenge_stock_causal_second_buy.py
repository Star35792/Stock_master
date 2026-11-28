"""Replay the second buy from information available before its opening."""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import date

import duckdb

from app.config.settings import settings
from app.repositories.research_read import WarmResearchReadRepository
from scripts.research.challenge_conditional_fill_paths import (
    BUY_BUDGET,
    CASES,
    LOT,
    THROUGH,
    Account,
    Order,
    SecondBuyDecision,
    SecondBuySnapshot,
    _fee,
    _markdown_ledger,
    _plans,
    read_tape,
    replay,
)
from scripts.research.challenge_conditional_portfolio_drawdown import MAX_DRAWDOWN, price_step
from scripts.research.challenge_stock_drawdown_path import (
    ExitPosition,
    drawdown_bound,
    replay_deadlines,
    sale_fee_cap,
)
from scripts.research.freeze_stock_condition_candidates import REFUSALS

BUY_VALID_OPENS = 2
MISSED_HANDOVERS = 2

REASONS = {
    "already_held": "已持相同标的",
    "prior_close_unverified": "上一收盘价格或状态缺证据",
    "first_lot_size": "首仓股数不符整手模型",
    "age_window": "首仓在上一收盘的年龄不在 2 至 3 日",
    "buy_window": "计划有效期不足两个开盘",
    "historical_drawdown": "历史盘中上界已达到门槛",
    "out_of_reach": "限价在两开盘普通价带情景外",
    "buy_budget": "预留超现金或单笔预算",
    "cash_after_fees": "现金不足以覆盖保守退出费用",
    "path_risk": "同路径盘中回撤上界达到门槛",
    "research_buy": "研究路径允许提交两开盘条件单",
}


def evaluate_second_buy(snapshot: SecondBuySnapshot) -> SecondBuyDecision:
    if snapshot.held.quantity != LOT or snapshot.candidate.quantity != LOT:
        return SecondBuyDecision("first_lot_size")
    if snapshot.held_age not in (2, 3):
        return SecondBuyDecision("age_window")
    if snapshot.maximum_valid_opens < BUY_VALID_OPENS:
        return SecondBuyDecision("buy_window")
    if snapshot.drawdown_ceiling >= MAX_DRAWDOWN:
        return SecondBuyDecision("historical_drawdown", ceiling=snapshot.drawdown_ceiling)
    low = high = snapshot.candidate.close
    for _ in range(BUY_VALID_OPENS):
        low = price_step(snapshot.candidate.symbol, low, rising=False)
        high = price_step(snapshot.candidate.symbol, high, rising=True)
    if not low <= snapshot.limit <= high:
        return SecondBuyDecision("out_of_reach")

    order = Order("buy", snapshot.candidate.symbol, LOT, snapshot.limit, None)
    reserve = snapshot.limit * LOT + _fee(order, snapshot.decision_date, snapshot.limit, LOT)
    if reserve > min(snapshot.cash, BUY_BUDGET):
        return SecondBuyDecision("buy_budget", reserve=reserve)
    deadlines = replay_deadlines(REFUSALS, first_age=snapshot.held_age,
                                 buy_valid_opens=BUY_VALID_OPENS,
                                 missed_handover_opens=MISSED_HANDOVERS)
    legs = (ExitPosition(snapshot.held, deadlines[0]),
            ExitPosition(snapshot.candidate, deadlines[1]))
    fees = [sale_fee_cap(leg, snapshot.decision_date) for leg in legs]
    debit = reserve + sum(fees)
    if debit >= snapshot.cash:
        return SecondBuyDecision("cash_after_fees", reserve=reserve)
    peak = max(snapshot.peak_ceiling, snapshot.cash + snapshot.held.close * LOT)
    common = dict(cash=snapshot.cash, prior_peak=peak, intraday=True)
    unfilled = drawdown_bound(legs[:1], total_debit=fees[0], **common)
    filled = drawdown_bound(legs, total_debit=debit, **common)
    ceiling = max(unfilled.ceiling, filled.ceiling)
    if ceiling >= MAX_DRAWDOWN:
        return SecondBuyDecision("path_risk", ceiling, reserve)
    return SecondBuyDecision("research_buy", ceiling, reserve, BUY_VALID_OPENS)


def _decision_table(state: Account) -> list[str]:
    table = [
        "| 决策日 | 上一收盘日 | 次单标的 | 首仓年龄 | 上一收盘价 | 次单限价 |"
        " 决策时现金 | 历史盘中峰值上界 | 历史盘中回撤上界 | 预留 | 本次盘中上界 | 决策 |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for review in state.second_buy_reviews:
        decision = review.decision
        close = f"{review.reference_close:.2f}" if review.reference_close is not None else "—"
        ceiling = f"{decision.ceiling:.4%}" if decision.ceiling is not None else "—"
        reserve = f"{decision.reserve:.2f}" if decision.reserve is not None else "—"
        table.append(f"| {review.day} | {review.previous_day} | {review.symbol} |"
                     f" {review.held_age} | {close} | {review.limit:.2f} |"
                     f" {review.cash:.2f} | {review.peak_ceiling:.2f} |"
                     f" {review.historical_drawdown:.4%} | {reserve} |"
                     f" {ceiling} | {REASONS[decision.reason]} |")
    return table


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--signal-date", type=date.fromisoformat, choices=tuple(CASES),
                        required=True)
    parser.add_argument("--diagnostic-tape", action="store_true",
                        help="允许缺原始执行证据的历史情景，明确为诊断")
    args = parser.parse_args()
    symbols = [row[0] for row in CASES[args.signal_date]]
    plans = _plans(CASES[args.signal_date], 3)
    with duckdb.connect(settings.metadata_db_path, read_only=True) as db:
        db.execute("BEGIN TRANSACTION")
        repo = WarmResearchReadRepository(db)
        tape = read_tape(repo, args.signal_date, symbols)
        reported = repo.reported_execution_keys(start_date=args.signal_date, end_date=THROUGH,
                                                 symbols=symbols)
        expected = {(symbol, day) for symbol in symbols for day in tape.days}
        matched = len(expected & reported)
    matched_label = f"{matched}/{len(expected)}"
    blocked = matched < len(expected) and not args.diagnostic_tape
    print("| 信号日 | 执行价带与状态证据 | 运行口径 |\n| --- | ---: | --- |")
    label = "执行证据不足，未回放" if blocked else "历史模拟情景"
    print(f"| {args.signal_date} | {matched_label} | {label} |")
    if blocked:
        return

    paths = list(replay(tape, plans, refusals=REFUSALS, second_buy=evaluate_second_buy))
    exemplar = max(paths, key=lambda path: (path.maximum_positions, len(path.second_buy_reviews)))
    counts = Counter(row.decision.reason for state in paths for row in state.second_buy_reviews)
    print("\n| 模拟路径 | 两股并存路径 | 期末仍有持仓 |")
    print("| ---: | ---: | ---: |")
    print(f"| {len(paths)} | {sum(path.maximum_positions == 2 for path in paths)} |"
          f" {sum(bool(path.holdings) for path in paths)} |")
    print("\n| 次单决策 | 各分支累计次数 |\n| --- | ---: |")
    for reason, count in counts.most_common():
        print(f"| {REASONS[reason]} | {count} |")
    if not counts:
        print("| 无次单评估 | 0 |")
    print("\n| 展示路径 | 期末现金 | 期末净值 |\n| --- | ---: | ---: |")
    print(f"| 按持仓数、决策记录数取首个最深情景 | {exemplar.cash:.2f} | {exemplar.equity:.2f} |")
    if exemplar.second_buy_reviews:
        print("\n".join(("", *_decision_table(exemplar))))
    print("\n".join(("", *_markdown_ledger(tape, exemplar))))


if __name__ == "__main__":
    main()
