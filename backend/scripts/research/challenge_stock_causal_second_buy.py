"""Replay the second buy from information available before its opening."""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import duckdb

from app.config.settings import settings
from app.repositories.market.price_limit_evidence import TRUSTED_STOCK_BAR
from app.repositories.research_read import WarmResearchReadRepository
from scripts.research.audit_stock_historical_valuation import _filings, issuer_reprice
from scripts.research.challenge_conditional_fill_paths import (
    BUY_BUDGET,
    CASES,
    HOLD_SESSIONS,
    INITIAL_CASH,
    LOT,
    THROUGH,
    Account,
    Order,
    SecondBuyDecision,
    SecondBuySnapshot,
    Tape,
    _fee,
    _known_close,
    _markdown_ledger,
    _plans,
    read_tape,
    replay,
)
from scripts.research.challenge_conditional_portfolio_drawdown import (
    MAX_DRAWDOWN,
    Position,
    price_step,
)
from scripts.research.challenge_stock_drawdown_path import (
    ExitPosition,
    drawdown_bound,
    replay_deadlines,
    sale_fee_cap,
)
from scripts.research.freeze_stock_condition_candidates import (
    PICKS,
    REFUSALS,
    SHANGHAI,
    _rank_signals,
    _sessions,
    _signal_pool,
)

BUY_VALID_OPENS = 2
MISSED_HANDOVERS = 2
AUCTION = time(9, 15)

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


@dataclass(frozen=True)
class PriorVersion:
    cutoff: datetime
    created: datetime | None
    updated: datetime | None
    raw_imported: datetime | None
    selected_raw_id: int | None
    raw_matches: bool | None

    @property
    def reason(self) -> str:
        if self.created is None or self.updated is None:
            return "缺市场行或版本时刻"
        if not self.created <= self.updated < self.cutoff:
            return "市场版本不在截点前"
        if not self.raw_matches or self.raw_imported is None:
            return "原始行缺失或价量不一致"
        if self.raw_imported > self.updated:
            return "选定原始行晚于市场版本"
        return "通过"


@dataclass(frozen=True)
class InitialSelection:
    cutoff: datetime
    ranked: int
    ranking_reason: str
    quotes: dict[str, str]

    @property
    def verified(self) -> bool:
        return self.ranking_reason == "通过" and len(self.quotes) == PICKS and all(
            reason == "通过" for reason in self.quotes.values()
        )


def initial_selection(db: duckdb.DuckDBPyConnection, tape: Tape) -> InitialSelection:
    """Check the historical candidate order and quoted limits before replay."""
    execution = tape.days[0]
    cutoff = datetime.combine(execution, AUCTION, SHANGHAI)
    sessions = _sessions(db, execution, cutoff - timedelta(microseconds=1))
    if sessions[-1] != tape.review:
        raise ValueError("the first replay opening must directly follow the signal session")
    rows = CASES[tape.review]
    signals, complete, _, _ = _signal_pool(db, sessions, cutoff)
    ordered, _, _ = _rank_signals(signals)
    rebuilt = [(entry.symbol, entry.technical_limit, entry.close) for entry in ordered[:PICKS]]
    frozen = [(symbol, Decimal(technical), Decimal(close)) for symbol, technical, close, _ in rows]
    if rebuilt != frozen:
        ranking_reason = "重建顺序、收盘或技术价不符"
    elif any(max(row[6], row[11]) > row[5] for history in complete.values() for row in history):
        ranking_reason = "重建池有原始行或市场建档晚于市场更新"
    else:
        ranking_reason = "通过"

    quotes = {}
    for symbol, technical, close, old in rows:
        filings, ready = _filings(db, symbol, tape.review, cutoff)
        if ready is None or ready >= cutoff:
            quotes[symbol] = "截点前缺完整发行人收据"
            continue
        price = issuer_reprice(symbol, Decimal(close), Decimal(technical), filings)
        matches = price["limit"] == Decimal(old) if old else price["ttm_common_profit"] <= 0
        quotes[symbol] = "通过" if matches else "财报复算与旧限价不符"
    return InitialSelection(cutoff, len(signals), ranking_reason, quotes)


def prior_versions(
    db: duckdb.DuckDBPyConnection, tape: Tape, symbols: list[str],
) -> dict[tuple[str, date], PriorVersion]:
    """Audit each current daily version at the next session's pre-auction cutoff."""
    if not symbols or not tape.days:
        return {}
    previous = (tape.review, *tape.days[:-1])
    rows = db.execute(f"""
        SELECT b.symbol, b.trade_date, b.created_at, b.updated_at, r.imported_at, b.selected_raw_id,
          r.symbol=b.symbol AND r.trade_date=b.trade_date AND r.adjust_type=b.adjust_type
          AND r.security_type=b.security_type AND r.open=b.open AND r.high=b.high AND r.low=b.low
          AND r.close=b.close AND r.volume IS NOT DISTINCT FROM b.volume
          AND r.amount IS NOT DISTINCT FROM b.amount
        FROM market.daily_bar b LEFT JOIN raw.daily_bar r ON r.id=b.selected_raw_id
        WHERE {TRUSTED_STOCK_BAR} AND b.symbol IN (SELECT unnest(?))
          AND b.trade_date IN (SELECT unnest(?))
    """, [symbols, list(previous)]).fetchall()
    by_key = {(symbol, day): clocks for symbol, day, *clocks in rows}
    if len(by_key) != len(rows):
        raise ValueError("ambiguous currently retained daily versions")
    return {
        (symbol, day): PriorVersion(datetime.combine(next_day, AUCTION, SHANGHAI),
                                    *by_key.get((symbol, day), (None,) * 5))
        for day, next_day in zip(previous, tape.days, strict=True) for symbol in symbols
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


def _local_stamp(mark: datetime | None) -> str:
    return mark.astimezone(SHANGHAI).strftime("%m-%d %H:%M") if mark is not None else "—"


def _decision_table(state: Account, versions: dict[tuple[str, date], PriorVersion]) -> list[str]:
    table = [
        "| 决策日 | 上一收盘日 | 次单标的 | 首仓年龄 | 上一收盘价 | 次单限价 |"
        " 决策时现金 | 历史盘中峰值上界 | 历史盘中回撤上界 | 预留 | 本次盘中上界 |"
        " 决策 | 首仓和候选当前行情版本 |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |",
    ]
    input_keys = set()
    for review in state.second_buy_reviews:
        decision = review.decision
        close = f"{review.reference_close:.2f}" if review.reference_close is not None else "—"
        ceiling = f"{decision.ceiling:.4%}" if decision.ceiling is not None else "—"
        reserve = f"{decision.reserve:.2f}" if decision.reserve is not None else "—"
        prior_holdings = next((a.shares_after for a in reversed(state.attempts)
                               if a.day < review.day), ())
        symbols = (*[symbol for symbol, _ in prior_holdings], review.symbol)
        input_keys.update((symbol, review.previous_day) for symbol in symbols)
        clocks = "、".join(
            f"{symbol} {versions[symbol, review.previous_day].reason}"
            for symbol in sorted(set(symbols))
        )
        table.append(f"| {review.day} | {review.previous_day} | {review.symbol} |"
                     f" {review.held_age} | {close} | {review.limit:.2f} |"
                     f" {review.cash:.2f} | {review.peak_ceiling:.2f} |"
                     f" {review.historical_drawdown:.4%} | {reserve} |"
                     f" {ceiling} | {REASONS[decision.reason]} | {clocks} |")
    table.extend(("", "| 次单输入证券 | 输入日 | 截止（北京时间） | 市场建档 | 市场更新 |"
                  " 选定 raw ID | raw 实收入库 | 结论 |",
                  "| --- | --- | --- | --- | --- | ---: | --- | --- |"))
    for symbol, day in sorted(input_keys, key=lambda key: (key[1], key[0])):
        row = versions[symbol, day]
        table.append(f"| {symbol} | {day} | {_local_stamp(row.cutoff)} |"
                     f" {_local_stamp(row.created)} | {_local_stamp(row.updated)} |"
                     f" {row.selected_raw_id or '—'} | {_local_stamp(row.raw_imported)} |"
                     f" {row.reason} |")
    return table


def _ready_to_replay(
    reported: int, versions: dict[tuple[str, date], PriorVersion], selection: InitialSelection,
) -> bool:
    return selection.verified and bool(versions) and reported == len(versions) and all(
        version.reason == "通过" for version in versions.values()
    )


def _path_table(paths: list[Account]) -> list[str]:
    table = [
        "| 情景编号 | 成交买入次数 | 成交卖出次数 | 最多同时持有证券数 |"
        " 期末持仓（股） | 期末现金 | 期末净值 | 窗内收盘最大回撤 |"
        " 窗内盘中回撤上界 | 期末退出状态 |",
        "| ---: | ---: | ---: | ---: | --- | ---: | ---: | ---: | ---: | --- |",
    ]
    for number, path in enumerate(paths, 1):
        fills = Counter(a.order.side for a in path.attempts if a.fill_quantity > 0)
        holdings = "、".join(f"{p.symbol} {p.quantity}" for p in path.holdings) or "空仓"
        if path.pending and path.pending.side == "buy":
            status = f"待买 {path.pending.symbol}，须确认撤销"
        elif path.holdings:
            status = "持仓未退出"
        else:
            status = "空仓，无活动单"
        table.append(
            f"| {number} | {fills['buy']} | {fills['sell']} | {path.maximum_positions} |"
            f" {holdings} | {path.cash:.2f} | {path.equity:.2f} |"
            f" {path.drawdown:.4%} | {path.drawdown_ceiling:.4%} | {status} |"
        )
    return table


def _exit_tail_legs(tape: Tape, path: Account, refusals: int) -> tuple[ExitPosition, ...]:
    """Latest whole-lot exits, with no more buys and one attempt per opening."""
    if path.pending and path.pending.side == "buy":
        return ()
    pending_symbol = path.pending.symbol if path.pending else None
    holdings = sorted(path.holdings, key=lambda p: (p.symbol != pending_symbol, p.acquired))
    last_index = len(tape.days) - 1
    deadline = 0
    legs = []
    for holding in holdings:
        close = _known_close(tape, holding.symbol, tape.days[-1])
        if close is None or holding.quantity != LOT:
            return ()
        due = 1 if holding.symbol == pending_symbol else (
            holding.acquired + HOLD_SESSIONS - last_index
        )
        deadline = max(due, deadline + 1) + refusals
        legs.append(ExitPosition(Position(holding.symbol, holding.quantity, close), deadline))
    return tuple(legs)


def _exit_tail_table(tape: Tape, paths: list[Account]) -> list[str]:
    table = [
        "| 未退出情景 | 窗后每股可连续零成交次数（假设） | 最迟完成开盘序号 |"
        " 整手退出费用上界 | 含窗后盘中回撤上界 |",
        "| ---: | ---: | --- | ---: | ---: |",
    ]
    for number, path in enumerate(paths, 1):
        if not path.holdings:
            continue
        for refusals in (0, 3, REFUSALS):
            legs = _exit_tail_legs(tape, path, refusals)
            if not legs:
                table.append(f"| {number} | — | 待买未撤销或末日持仓输入缺证据 | — | — |")
                break
            fees = sum(sale_fee_cap(leg, tape.days[-1]) for leg in legs)
            tail = drawdown_bound(legs, cash=path.cash, prior_peak=path.peak_ceiling,
                                  total_debit=fees, intraday=True)
            ceiling = max(path.drawdown_ceiling, tail.ceiling)
            deadlines = "、".join(f"{leg.position.symbol} 第 {leg.last_open} 开" for leg in legs)
            table.append(f"| {number} | {refusals} | {deadlines} | {fees:.4f} | {ceiling:.4%} |")
    if len(table) == 2:
        return []
    table.append("| — | 无可验证拒卖上限 | 无有效交接与退出证据 | — | 无法验证 |")
    return table


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--signal-date", type=date.fromisoformat, choices=tuple(CASES),
                        required=True)
    parser.add_argument("--diagnostic-tape", action="store_true",
                        help="显式运行使用原冻结诊断价的事后情景")
    parser.add_argument("--ledger-path", type=int, help="查看指定情景的逐日账本，从 1 起")
    args = parser.parse_args(argv)
    if args.ledger_path is not None and args.ledger_path < 1:
        parser.error("--ledger-path 需要从 1 起的情景编号")
    symbols = [row[0] for row in CASES[args.signal_date]]
    plans = _plans(CASES[args.signal_date], 3)
    with duckdb.connect(settings.metadata_db_path, read_only=True) as db:
        db.execute("BEGIN TRANSACTION")
        repo = WarmResearchReadRepository(db)
        tape = read_tape(repo, args.signal_date, symbols)
        selection = initial_selection(db, tape)
        reported = repo.reported_execution_keys(start_date=args.signal_date, end_date=THROUGH,
                                                 symbols=symbols)
        expected = {(symbol, day) for symbol in symbols for day in tape.days}
        matched = len(expected & reported)
        versions = prior_versions(db, tape, symbols)
    matched_label = f"{matched}/{len(expected)}"
    reasons = Counter(version.reason for version in versions.values())
    qualified = _ready_to_replay(matched, versions, selection)
    blocked = not qualified and not args.diagnostic_tape
    print("| 信号日 | 执行价带与状态证据 | 开盘前行情版本 | 运行口径 |"
          "\n| --- | ---: | ---: | --- |")
    label = "事后诊断情景" if args.diagnostic_tape else (
        "证据不足，未回放" if blocked else "历史模拟情景"
    )
    print(f"| {args.signal_date} | {matched_label} | {reasons['通过']}/{len(versions)} | {label} |")
    print("\n| 选股及报价截止（北京时间） | 重建池股票数 | 冻结排名、收盘与技术价 |"
          " 财报价通过数 |\n| --- | ---: | --- | ---: |")
    passed = sum(reason == "通过" for reason in selection.quotes.values())
    print(f"| {selection.cutoff.isoformat()} | {selection.ranked} | {selection.ranking_reason} |"
          f" {passed}/{len(selection.quotes)} |")
    print("\n| 冻结席位 | 冻结限价 | 截点前发行人财报核对 |\n| --- | ---: | --- |")
    for symbol, _, _, old in CASES[args.signal_date]:
        print(f"| {symbol} | {old or '无诊断价'} | {selection.quotes[symbol]} |")
    print("\n| 开盘前行情版本核对 | 证券日 |\n| --- | ---: |")
    for reason, count in reasons.most_common():
        print(f"| {reason} | {count} |")
    if blocked:
        print("\n| 研究委托 | 成交 | 持仓 | 初始现金 |\n| ---: | ---: | --- | ---: |")
        print(f"| 0 | 0 | 空仓 | {INITIAL_CASH:,.2f} |")
        return

    paths = list(replay(tape, plans, refusals=REFUSALS, second_buy=evaluate_second_buy))
    if args.ledger_path is not None and args.ledger_path > len(paths):
        parser.error(f"--ledger-path 的有效情景编号为 1 至 {len(paths)}")
    if args.ledger_path is None:
        number, example = max(
            enumerate(paths, 1),
            key=lambda entry: (entry[1].maximum_positions, len(entry[1].second_buy_reviews)),
        )
    else:
        number, example = args.ledger_path, paths[args.ledger_path - 1]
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
    print("\n".join(("", *_path_table(paths))))
    tail = _exit_tail_table(tape, paths)
    if tail:
        print("\n".join(("", *tail)))
    print(f"\n| 下方逐日账本对应情景编号 |\n| ---: |\n| {number} |")
    if example.second_buy_reviews:
        print("\n".join(("", *_decision_table(example, versions))))
    print("\n".join(("", *_markdown_ledger(tape, example))))


if __name__ == "__main__":
    main()
