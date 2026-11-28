"""Bound two-stock drawdown while retaining the price path between a peak and a trough."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from fractions import Fraction
from itertools import product

import duckdb

from app.config.settings import settings
from scripts.research.audit_stock_common_equity_limits import audit as audit_common_equity
from scripts.research.audit_stock_condition_valuation import (
    EXECUTION_DAY,
    audit as audit_original_issuers,
)
from scripts.research.audit_stock_valuation_coverage import audit
from scripts.research.challenge_conditional_fill_paths import (
    HOLD_SESSIONS,
    INITIAL_CASH,
    LOT,
    VALID_OPENS,
    Order,
    _fee,
)
from scripts.research.challenge_conditional_portfolio_drawdown import (
    CENT,
    MAX_DRAWDOWN,
    Position,
    price_step,
)
from scripts.research.challenge_stock_second_buy import challenge as prior_challenge
from scripts.research.compare_stock_condition_eligibility import ELIGIBLE
from scripts.research.freeze_stock_condition_candidates import REFUSALS, SHANGHAI

DOWN_FACTOR = Fraction(9, 10)
UP_FACTOR = Fraction(11, 10)
TICK = Fraction(CENT)


@dataclass(frozen=True)
class ExitPosition:
    position: Position
    last_open: int


@dataclass(frozen=True)
class DrawdownBound:
    ceiling: Decimal
    peak_day: int | None


def _price_interval(leg: ExitPosition) -> list[tuple[Decimal, Decimal]]:
    low = high = leg.position.close
    result = [(low, high)]
    for _ in range(leg.last_open):
        low = price_step(leg.position.symbol, low, rising=False)
        high = price_step(leg.position.symbol, high, rising=True)
        result.append((low, high))
    return result


def _future_value_floor(day: int, deadline: int, *, intraday: bool) -> tuple[Fraction, Fraction]:
    """Return affine coefficients for a later value given its value on the peak day."""
    # At a close after the deadline the realized sale value is already fixed.
    if day > deadline or (day == deadline and not intraday):
        return Fraction(1), Fraction(0)
    from_previous_close = intraday and day > 0
    steps = deadline - day + int(from_previous_close)
    slope = DOWN_FACTOR ** steps
    rounding = TICK * (1 - slope) / (1 - DOWN_FACTOR)
    if from_previous_close:
        slope /= UP_FACTOR
        rounding += slope * TICK
    return slope, -rounding


def drawdown_bound(
    legs: tuple[ExitPosition, ...], *, cash: Decimal, prior_peak: Decimal,
    total_debit: Decimal, intraday: bool,
) -> DrawdownBound:
    """Keep realized gross sale cash and apply independent bounds to cumulative debits."""
    symbols = {leg.position.symbol for leg in legs}
    if (not 1 <= len(legs) <= 2 or len(symbols) != len(legs)
            or any(type(leg.last_open) is not int or not 1 <= leg.last_open <= 100 for leg in legs)
            or not all(value.is_finite() for value in (cash, prior_peak, total_debit))
            or not 0 <= total_debit < cash or prior_peak <= 0):
        raise ValueError("need one or two distinct positions, bounded deadlines and positive cash")
    profiles = tuple(_price_interval(leg) for leg in legs)
    top_cash = Fraction(cash)
    floor_cash = top_cash - Fraction(total_debit)
    minimum = floor_cash + sum(Fraction(profile[-1][0]) * leg.position.quantity
                               for profile, leg in zip(profiles, legs, strict=True))
    worst = max(Fraction(0), 1 - minimum / Fraction(prior_peak))
    peak_day = None

    for day in range(1 + max(leg.last_open for leg in legs)):
        coefficients = [_future_value_floor(day, leg.last_open, intraday=intraday) for leg in legs]
        endpoints = [profile[min(day, leg.last_open)]
                     for profile, leg in zip(profiles, legs, strict=True)]
        # The ratio of two affine functions with a positive denominator has an extremum
        # at a corner of this rectangle. The independent price intervals can overstate risk.
        for prices in product(*endpoints):
            gross_peak = top_cash
            gross_trough = floor_cash
            for price, leg, (slope, intercept) in zip(prices, legs, coefficients, strict=True):
                value = Fraction(price) * leg.position.quantity
                gross_peak += value
                gross_trough += slope * value + intercept * leg.position.quantity
            decline = 1 - gross_trough / gross_peak
            if decline > worst:
                worst, peak_day = decline, day

    scaled = min(worst, Fraction(1)) * 10**12
    ceiling = Decimal(-(-scaled.numerator // scaled.denominator)).scaleb(-12)
    return DrawdownBound(ceiling, peak_day)


def replay_deadlines(
    refusals: int, *, missed_handover_opens: int = 0, first_age: int = 0,
    buy_valid_opens: int = VALID_OPENS,
) -> tuple[int, int]:
    """Count from a second buy decision with the first lot already held at the prior close."""
    counts = (refusals, missed_handover_opens, first_age, buy_valid_opens)
    if (any(type(v) is not int for v in counts)
            or not 0 <= first_age < HOLD_SESSIONS - 1
            or not 1 <= buy_valid_opens <= VALID_OPENS
            or min(refusals, missed_handover_opens) < 0):
        raise ValueError("invalid buy window or first lot is already due at the next open")
    # The second buy clears by its last valid opening, with or without a fill.
    first_end = max(HOLD_SESSIONS - first_age, 1 + buy_valid_opens) + refusals
    second_start = max(buy_valid_opens + HOLD_SESSIONS, first_end + 1) + missed_handover_opens
    return first_end, second_start + refusals


def sale_fee_cap(leg: ExitPosition, fee_date: date) -> Decimal:
    highest = _price_interval(leg)[-1][1]
    shares = leg.position.quantity
    order = Order("sell", leg.position.symbol, shares, highest, None)
    return _fee(order, fee_date, highest, shares)


def _pair_bounds(row: dict, legs: tuple[ExitPosition, ...]) -> tuple[DrawdownBound, DrawdownBound]:
    sell_fees = [sale_fee_cap(leg, EXECUTION_DAY) for leg in legs]
    cash = row["available_cash"]
    prior_peak = max(INITIAL_CASH, cash + legs[0].position.close * LOT)
    bounds = []
    for intraday in (False, True):
        unfilled = drawdown_bound(legs[:1], cash=cash, prior_peak=prior_peak,
                                  total_debit=sell_fees[0], intraday=intraday)
        filled = drawdown_bound(legs, cash=cash, prior_peak=prior_peak,
                                total_debit=row["second_reserve"] + sum(sell_fees),
                                intraday=intraday)
        bounds.append(max((unfilled, filled), key=lambda bound: bound.ceiling))
    return bounds[0], bounds[1]


def compare(rows: list[dict]) -> list[dict]:
    observed = {row["symbol"]: row["close"] for row in rows}
    comparisons = []
    for row in prior_challenge(rows):
        slots = row["per_stock"].slots
        positions = tuple(Position(slot.symbol, LOT, observed[slot.symbol]) for slot in slots)
        original_legs = tuple(ExitPosition(position, slot.last_open)
                              for position, slot in zip(positions, slots, strict=True))
        faster_legs = tuple(ExitPosition(position, deadline) for position, deadline
                            in zip(positions, replay_deadlines(REFUSALS), strict=True))
        delayed_legs = tuple(ExitPosition(position, deadline) for position, deadline in zip(
            positions, replay_deadlines(REFUSALS, missed_handover_opens=1), strict=True,
        ))
        original_close, original_intraday = _pair_bounds(row, original_legs)
        replay_close, replay_intraday = _pair_bounds(row, faster_legs)
        delayed_close, delayed_intraday = _pair_bounds(row, delayed_legs)
        comparisons.append({**row, "close": original_close, "intraday": original_intraday,
                            "replay_close": replay_close, "replay_intraday": replay_intraday,
                            "delayed_close": delayed_close, "delayed_intraday": delayed_intraday})
    return sorted(comparisons, key=lambda row: (row["replay_intraday"].ceiling,
                                               row["first"], row["second"]))


def _issuer_prices(db: duckdb.DuckDBPyConnection, cutoff: datetime) -> list[dict]:
    candidates = []
    original = audit_original_issuers(db, cutoff)["candidates"]
    for row in original:
        day = row["ordinary_band_first_possible_touch"]
        if day is not None and day <= VALID_OPENS:
            candidates.append({**row, "scenario_limit": row["audited_research_limit"],
                               "reason": ELIGIBLE})
    for row in audit_common_equity(db, cutoff)["rows"]:
        reported = row.get("reported", {})
        if reported.get("first_day") is not None:
            candidates.append({**row, "scenario_limit": reported["limit"], "reason": ELIGIBLE})
    return candidates


def _table(rows: list[dict], cutoff: datetime, *, issuer_only: bool) -> str:
    lines = [
        "| 读取截点 | 估值口径 | 退出时限情景 | 二股方案数 | 收盘上界 <30% | 盘中上界 <30% |"
        " 批准股数 | 委托／成交 | 持仓 | 现金 |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | --- | ---: |",
    ]
    replay = replay_deadlines(REFUSALS)
    delayed = replay_deadlines(REFUSALS, missed_handover_opens=1)
    basis = "发行人披露" if issuer_only else "供应商报价"
    for title, close, intraday in (
        ("原退出时限", "close", "intraday"),
        (f"重放当日确认，最迟第 {replay[0]}／{replay[1]} 开盘", "replay_close", "replay_intraday"),
        (f"交接漏一开盘，最迟第 {delayed[0]}／{delayed[1]} 开盘",
         "delayed_close", "delayed_intraday"),
    ):
        lines.append(f"| {cutoff.isoformat()} | {basis} | {title} | {len(rows)} |"
                     f" {sum(row[close].ceiling < MAX_DRAWDOWN for row in rows)} |"
                     f" {sum(row[intraday].ceiling < MAX_DRAWDOWN for row in rows)} |"
                     f" 0 | 0／0 | 空仓 | {INITIAL_CASH:,.2f} 元 |")
    lines.extend(["", "| 第一股 | 第二股 | 买价一／二 | 模型两单成交后现金 |"
                  " 原独立上界 | 原时限收盘 | 原时限盘中 |"
                  " 当日确认收盘 | 当日确认盘中 | 漏一开盘的盘中上界 | 盘中上界取值日 |",
                  "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"])
    for row in rows:
        day = row["replay_intraday"].peak_day
        lines.append(
            f"| {row['first']} | {row['second']} |"
            f" {row['first_limit']:.2f}／{row['second_limit']:.2f} |"
            f" {row['both_filled_cash']:.2f} | {row['per_stock'].drawdown_ceiling:.4%} |"
            f" {row['close'].ceiling:.4%} | {row['intraday'].ceiling:.4%} |"
            f" {row['replay_close'].ceiling:.4%} | {row['replay_intraday'].ceiling:.4%} |"
            f" {row['delayed_intraday'].ceiling:.4%} |"
            f" {day if day is not None else '历史峰值'} |"
        )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", type=datetime.fromisoformat, required=True)
    parser.add_argument("--issuer-only", action="store_true")
    args = parser.parse_args()
    if args.as_of.utcoffset() is None or args.as_of > datetime.now(SHANGHAI):
        parser.error("--as-of requires a timezone offset and an elapsed cutoff")
    with duckdb.connect(settings.metadata_db_path, read_only=True) as db:
        db.execute("SET TimeZone = 'UTC'")
        db.execute("BEGIN TRANSACTION")
        rows = _issuer_prices(db, args.as_of) if args.issuer_only else audit(db, args.as_of)["rows"]
    print(_table(compare(rows), args.as_of, issuer_only=args.issuer_only))


if __name__ == "__main__":
    main()
