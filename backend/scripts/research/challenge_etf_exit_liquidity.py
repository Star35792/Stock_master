"""Bound the number of blocked opens needed for the deposit/ETF exit to breach 30%."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, localcontext
from itertools import groupby
from types import SimpleNamespace

import duckdb

from app.backtest import build_fee_model
from app.backtest.engine import BacktestResult
from app.backtest.fees import FeeModel
from app.backtest.tradability import AShareTradabilityPolicy
from scripts.research.challenge_deposit_benchmark import RATE_SHA256, RateTable, load_rates
from scripts.research.challenge_deposit_equity_exit import (
    DOWN,
    RETAINED,
    UP,
    bank_bases,
    both_books,
)
from scripts.research.challenge_deposit_equity_sleeve import DEPOSIT_PRINCIPAL, LOT, hybrid_values
from scripts.research.challenge_etf_entry_windows import (
    ETF_TICK,
    HORIZONS,
    LEGACY_REVIEW,
    REVIEW_INTERVAL,
    SOURCE_SHA,
    SYMBOL,
    Market,
    read_market,
)

MAX_OPENS = 80
HALF_TICK = ETF_TICK / 2
BPS = 15


@dataclass(frozen=True)
class HeldState:
    price: Decimal
    quantity: int
    other_wealth: Decimal
    previous_peak: Decimal

    def __post_init__(self) -> None:
        if (self.price < ETF_TICK or self.price % ETF_TICK != 0 or self.quantity <= 0
            or self.other_wealth < self.quantity * HALF_TICK / (1 - DOWN)
            or self.previous_peak < self.wealth_at(self.price)):
            raise ValueError("price, cash, held quantity or peak falls outside the proof domain")

    def wealth_at(self, price: Decimal) -> Decimal:
        return self.other_wealth + self.quantity * price


@dataclass(frozen=True)
class BreachPath:
    rises: int
    falls: int
    peak_price: Decimal
    terminal_price: Decimal
    peak_equity: Decimal
    terminal_equity: Decimal

    def breaches(self) -> bool:
        return self.terminal_equity < RETAINED * self.peak_equity

    def describe(self) -> dict:
        return {**asdict(self), "blocked_opens": self.rises + self.falls,
                "drawdown": 1 - self.terminal_equity / self.peak_equity}


def rounded(price: Decimal, factor: Decimal) -> Decimal:
    return (price * factor).quantize(ETF_TICK, rounding=ROUND_HALF_UP)


def shortest_breach(state: HeldState) -> tuple[int | None, BreachPath | None]:
    """An outer continuous band proves a lower bound. A tick path supplies a witness."""
    continuous_day, witness = None, None
    with localcontext() as context:
        context.prec = 256  # Enough to keep 80 successive quote steps exact.
        upper, tick_upper = [state.price], [state.price]
        down_factors = [Decimal(1)]
        down_allowance = [Decimal(0)]
        for _ in range(MAX_OPENS):
            upper.append(UP * upper[-1] + HALF_TICK)
            tick_upper.append(rounded(tick_upper[-1], UP))
            down_factors.append(DOWN * down_factors[-1])
            down_allowance.append(DOWN * down_allowance[-1] + HALF_TICK)

        tick_valleys = tick_upper.copy()
        for n in range(MAX_OPENS + 1):
            # At a fixed number of opens, the historic peak can be paired with all downs.
            historical_low = max(ETF_TICK, state.price * down_factors[n] - down_allowance[n])
            possible_peak = state.wealth_at(historical_low) < RETAINED * state.previous_peak
            for rises in range(n + 1):
                falls = n - rises
                if falls:
                    tick_valleys[rises] = rounded(tick_valleys[rises], DOWN)
                u = upper[rises]
                low = max(ETF_TICK, u * down_factors[falls] - down_allowance[falls])
                possible_peak |= state.wealth_at(low) < RETAINED * state.wealth_at(u)
                peak = max(state.previous_peak, state.wealth_at(tick_upper[rises]))
                path = BreachPath(rises, falls, tick_upper[rises], tick_valleys[rises], peak,
                                  state.wealth_at(tick_valleys[rises]))
                if witness is None and path.breaches():
                    witness = path
            if continuous_day is None and possible_peak:
                continuous_day = n
            if witness is not None:
                if continuous_day is None or continuous_day > witness.rises + witness.falls:
                    raise ValueError("a rounded price witness escaped the continuous outer bound")
                break
    return continuous_day, witness


def state_at(
    result: BacktestResult, days: list[date], bank: list[Decimal], trigger: date,
) -> HeldState:
    index = days.index(trigger)
    point = result.equity_curve[index]
    wealth = hybrid_values(result, days, bank)
    held = sum((trade.quantity if trade.side == "buy" else -trade.quantity)
               for trade in result.trades if trade.trade_date <= trigger)
    if point.trade_date != trigger or held <= 0 or point.market_value <= 0:
        raise ValueError("liquidity audit requires a held position at the observed close")
    return HeldState(point.market_value / held, held, wealth[index] - point.market_value,
                     max(wealth[:index + 1]))


def classify_open(bar: SimpleNamespace, policy: AShareTradabilityPolicy, fees: FeeModel) -> str:
    if bar.is_suspended:
        return "suspended"
    low, high = bar.limit_down, bar.limit_up
    if (bar.open is None or low is None or high is None or not 0 < low < high
        or not low <= bar.open <= high):
        return "unknown_price_band"
    if not policy.check(bar).can_sell:
        return "opening_at_lower_limit"
    quote = fees.apply(reference_price=bar.open, quantity=LOT, side="sell", symbol=SYMBOL,
                       security_type=bar.security_type, trade_date=bar.trade_date)
    return "sell_slippage_outside_band" if quote.fill_price < low else "no_price_block"


def history_open_audit(market: Market, bps: int) -> dict:
    fees = build_fee_model(
        fee_model_version="a_share_cost_v1", slippage_bps=Decimal(bps),
        sell_stamp_duty_rate=Decimal(0), transfer_fee_rate=Decimal(0), exchange_fee_rate=Decimal(0),
    )
    policy = AShareTradabilityPolicy()
    flags = [classify_open(bar, policy, fees) for bar in market.bars]
    known_blocks = {"suspended", "opening_at_lower_limit", "sell_slippage_outside_band"}
    runs = []
    sessions = list(zip(market.days, flags, strict=True))
    for blocked, group in groupby(sessions, key=lambda item: item[1] in known_blocks):
        if blocked:
            runs.append(list(group))
    return {"sessions": len(flags), "counts": Counter(flags),
            "max_consecutive_price_blocks": max(map(len, runs), default=0),
            "block_dates": [day for run in runs for day, _ in run]}


def make_price_path(opening: Decimal, rises: int, falls: int) -> Market:
    closes = [opening, opening]
    for factor in [UP] * rises + [DOWN] * falls:
        closes.append(rounded(closes[-1], factor))
    days = [date(2027, 1, 4) + timedelta(days=i) for i in range(len(closes))]
    bars = []
    for i, (day, close) in enumerate(zip(days, closes, strict=True)):
        previous = closes[max(0, i - 1)]
        lower = rounded(previous, DOWN)
        bars.append(SimpleNamespace(
            trade_date=day, symbol=SYMBOL, security_type="etf", adjust_type="none",
            open=previous if i < 2 else lower, close=close, is_suspended=False,
            limit_down=lower, limit_up=rounded(previous, UP),
        ))
    return Market(days, bars, [])


def fresh_witness(opening: Decimal) -> dict:
    # Read the first trigger from a rising-only path starting with a fill at the signal close.
    market = make_price_path(opening, 20, 0)
    bank = [DEPOSIT_PRINCIPAL] * len(market.days)
    _, held, trigger = both_books(market, 0, len(bank) - 1, BPS, bank, bank)
    if trigger is None:
        raise ValueError("the opening scenario never reached an exit trigger")
    state = state_at(held, market.days, bank, trigger)
    lower, witness = shortest_breach(state)
    if witness is None:
        raise ValueError("the rising opening scenario has no tick witness in scope")
    trigger_offset = market.days.index(trigger)
    first_rises = trigger_offset - 1
    audited = make_price_path(opening, first_rises + witness.rises, witness.falls)
    bank = [DEPOSIT_PRINCIPAL] * len(audited.days)
    _, active, same_trigger = both_books(audited, 0, len(bank) - 1, BPS, bank, bank)
    if (same_trigger != trigger or any(trade.side == "sell" for trade in active.trades)
        or len(active.execution_events) != witness.rises + witness.falls
        or state_at(active, audited.days, bank, trigger) != state):
        raise ValueError("the simulated opening path did not preserve the trigger or refusals")
    curve = hybrid_values(active, audited.days, bank)
    if max(curve) != witness.peak_equity or curve[-1] != witness.terminal_equity:
        raise ValueError("the simulated opening path did not reproduce the tick witness")
    return {"reference_close": opening, "rises_to_trigger": first_rises,
            "trigger_state": asdict(state), "minimum_lower_bound": lower,
            "verified_path": witness.describe()}


def replay_historical_witness(market: Market, rates: RateTable, row: dict) -> dict:
    start, cutoff = (market.days.index(row[key]) for key in ("review", "trigger"))
    path = row["path"]
    modeled = make_price_path(row["state"]["price"], path["rises"], path["falls"]).bars[2:]
    after = market.days[cutoff + 1:cutoff + 1 + len(modeled)]
    bank, vested = bank_bases(market.days[start:cutoff + 1], rates)
    tail = [SimpleNamespace(**{**vars(bar), "trade_date": day})
            for day, bar in zip(after, modeled, strict=True)]
    scenario = Market(
        market.days[start:cutoff + 1] + after, market.bars[start:cutoff + 1] + tail,
        [event for event in market.dividends if event.ex_date <= row["trigger"]],
    )
    bank.extend([bank[-1]] * len(tail))
    vested.extend([vested[-1]] * len(tail))
    _, result, trigger = both_books(scenario, 0, len(scenario.days) - 1, BPS, bank, vested)
    if trigger != row["trigger"] or any(trade.side == "sell" for trade in result.trades):
        raise ValueError("the historical trigger or frozen exit changed under synthetic prices")
    curve = hybrid_values(result, scenario.days, bank)
    refusals = sum(event.side == "sell" for event in result.execution_events)
    if (max(curve) != path["peak_equity"] or curve[-1] != path["terminal_equity"]
        or refusals != path["blocked_opens"]):
        raise ValueError("the historical case did not reproduce the rounded witness")
    return {"trigger": trigger, "refusals": refusals,
            "peak_equity": max(curve), "terminal_equity": curve[-1]}


def historical_triggers(market: Market, rates: RateTable) -> dict:
    start, last = LEGACY_REVIEW, len(market.days) - 1
    offsets = {day: i for i, day in enumerate(market.days)}
    rows = {}
    windows = Counter()
    for horizon in HORIZONS:
        for anchor in range(start, last - horizon + 1, REVIEW_INTERVAL):
            end = anchor + horizon
            days = market.days[anchor:end + 1]
            bank, vested = bank_bases(days, rates)
            _, result, trigger = both_books(market, anchor, end, BPS, bank, vested)
            if trigger is None:
                continue
            windows[horizon] += 1
            if (anchor, trigger) in rows:
                continue
            state = state_at(result, days, bank, trigger)
            cutoff = offsets[trigger]
            available = RateTable([quote for quote in rates.quotes if quote.effective < trigger])
            short_days = market.days[anchor:cutoff + 1]
            short_bank, short_vested = bank_bases(short_days, available)
            _, prefix, prefix_trigger = both_books(
                market, anchor, cutoff, BPS, short_bank, short_vested,
            )
            if (prefix_trigger != trigger
                or state_at(prefix, short_days, short_bank, trigger) != state):
                raise ValueError(f"future rows changed the start of the stress on {trigger}")
            lower, witness = shortest_breach(state)
            rows[anchor, trigger] = {
                "review": days[0], "trigger": trigger, "state": asdict(state),
                "minimum_lower_bound": lower, "path": witness.describe() if witness else None,
                "actual_blocked_opens": sum(event.side == "sell"
                                            for event in result.execution_events),
                "actual_sell_open": next((trade.trade_date for trade in result.trades
                                          if trade.side == "sell"), None),
            }
    witnessed = [row for row in rows.values() if row["path"] is not None]
    shortest = min(witnessed, default=None,
                   key=lambda row: (row["path"]["blocked_opens"], row["review"]))
    return {"triggered_windows_by_horizon": windows, "distinct_states": len(rows),
            "distinct_trigger_dates": len({trigger for _, trigger in rows}),
            "prefix_checks": len(rows),
            "states_without_witness": len(rows) - len(witnessed),
            "states_with_price_or_fee_rejection": sum(bool(row["actual_blocked_opens"])
                                                      for row in rows.values()),
            "states_with_observed_sell": sum(row["actual_sell_open"] is not None
                                            for row in rows.values()),
            "exact_minimum_count": sum(row["minimum_lower_bound"] == row["path"]["blocked_opens"]
                                       for row in witnessed),
            "shortest_lower_bound": min((row["minimum_lower_bound"] for row in witnessed),
                                        default=None),
            "minimum_tick_witness_by_blocked_open_count": Counter(
                row["path"]["blocked_opens"] for row in witnessed),
            "shortest_tick_witness": shortest,
            "confirmed_by_execution_replay": (
                replay_historical_witness(market, rates, shortest) if shortest else None
            )}


def main() -> None:
    with duckdb.connect("data/stock_master.duckdb", read_only=True) as connection:
        market = read_market(connection)
    report = {"equity_snapshot_sha256": SOURCE_SHA, "rate_snapshot_sha256": RATE_SHA256,
              "from": market.days[0], "through": market.days[-1],
              "openings": {bps: history_open_audit(market, bps) for bps in (15, 50)},
              "fresh": fresh_witness(market.bars[-1].close),
              "prior_triggers": historical_triggers(market, load_rates())}
    print(json.dumps(report, indent=2, default=str))


if __name__ == "__main__":
    main()
