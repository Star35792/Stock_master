"""Industry Brinson attribution on the audited ledger; cash earns zero."""

from collections import defaultdict
from decimal import Decimal

from app.repositories import backtest_diagnostics as repo
from app.repositories.backtest_diagnostics import Ledger
from app.repositories.research_monitoring import warm_market
from app.services.backtest_diagnostics import (
    DEFAULT_PARTICIPATION,
    FILL_TOLERANCE,
    MONEY_TOLERANCE,
    ZERO,
    audit,
    cost_scenarios,
    verified_market,
)


def _brinson(
    holdings: dict,
    start: dict,
    end: dict,
    nav: Decimal,
    overnight: dict,
) -> dict:
    """Equal-weight paired stocks. Industry labels and weights fixed at prior close."""
    peer_sum = defaultdict(Decimal)
    counts = defaultdict(int)
    for symbol, (label, px) in start.items():
        if label and symbol in end:
            peer_sum[label] += end[symbol][1] / px - 1
            counts[label] += 1
    mapped = sum(counts.values())
    if not mapped:
        return {"status": "insufficient_evidence", "unattributed": sum(overnight.values(), ZERO)}
    capital = defaultdict(Decimal)
    profit = defaultdict(Decimal)
    unknown = ZERO
    for symbol, value in holdings.items():
        label = start.get(symbol, (None, None))[0]
        if label not in counts or symbol not in end:
            unknown += overnight[symbol]
        else:
            capital[label] += value
            profit[label] += overnight[symbol]
    result = {"benchmark": ZERO, "allocation": ZERO, "selection": ZERO, "interaction": ZERO}
    for label, n in counts.items():
        benchmark_value = nav * n / mapped
        gap = capital[label] - benchmark_value
        benchmark_return = peer_sum[label] / n
        excess = profit[label] / capital[label] - benchmark_return if capital[label] else ZERO
        result["benchmark"] += benchmark_value * benchmark_return
        result["allocation"] += gap * benchmark_return
        result["selection"] += benchmark_value * excess
        result["interaction"] += gap * excess
    return {
        "status": "ok",
        "paired_stocks": mapped,
        "start_stocks": len(start),
        "unattributed": unknown,
        **result,
    }


def _factor_exposure(values: dict, holdings: dict, start, nav: Decimal) -> dict:
    results = {}
    for key, observations in values.items():
        covered = weighted = ZERO
        runs = set()
        for symbol, capital in holdings.items():
            if (start, symbol) not in observations:
                continue
            value, run_id = observations[start, symbol]
            covered += capital
            weighted += value * capital
            runs.add(run_id)
        results[key] = {
            "covered_weight": covered / nav,
            "held_weight": sum(holdings.values(), ZERO) / nav,
            "observed_contribution_to_exposure": weighted / nav if covered else None,
            "factor_run_ids": sorted(runs),
        }
    return results


def attribution(ledger: Ledger, bars: dict, peers: list, values: dict) -> dict:
    market = defaultdict(dict)
    for day, symbol, label, price in peers:
        if symbol in market[day]:
            raise ValueError("Duplicate market or industry row")
        market[day][symbol] = (label, price)
    trades = defaultdict(list)
    for fill in ledger.fills:
        trades[fill.day].append(fill)
    prior = None
    nav = ledger.initial
    held = defaultdict(int)
    daily = []
    total = defaultdict(Decimal)
    for day, _, _, equity in ledger.equity:
        capital = {s: q * bars[prior, s].close for s, q in held.items() if q}
        overnight = {s: held[s] * bars[day, s].close - v for s, v in capital.items()}
        parts = _brinson(capital, market[prior], market[day], nav, overnight) if prior else {}
        exposure = _factor_exposure(values, capital, prior, nav)
        effects = {
            key: parts.get(key, ZERO)
            for key in (
                "benchmark",
                "allocation",
                "selection",
                "interaction",
                "unattributed",
            )
        }
        if abs(sum(effects.values(), ZERO) - sum(overnight.values(), ZERO)) > MONEY_TOLERANCE:
            raise ValueError(f"Industry attribution failed on {day}")
        timing = slippage = fee = ZERO
        tolerance = MONEY_TOLERANCE
        for trade in trades[day]:
            qty = trade.signed_quantity
            held[trade.symbol] += qty
            timing += qty * (bars[day, trade.symbol].close - trade.reference)
            slippage -= qty * (trade.price - trade.reference)
            fee -= trade.fees
            tolerance += FILL_TOLERANCE * (trade.quantity + 1)
        effects.update(timing=timing, slippage=slippage, explicit_fees=fee)
        residual = equity - nav - sum(effects.values(), ZERO)
        if abs(residual) > tolerance:
            raise ValueError(f"Daily attribution failed on {day}")
        effects["rounding"] = residual
        for key, amount in effects.items():
            total[key] += amount
        daily.append(
            {
                "trade_date": day,
                "start_date": prior,
                "start_nav": nav,
                "end_nav": equity,
                "amounts": effects,
                "industry_status": parts.get("status", "initial_cash"),
                "paired_stocks": parts.get("paired_stocks"),
                "start_stocks": parts.get("start_stocks"),
                "prior_exposure": exposure,
            }
        )
        nav = equity
        prior = day
    return {
        "model": "bhb_paired_equal_weight_v1",
        "amounts": dict(total),
        "return_contributions": {k: v / ledger.initial for k, v in total.items()},
        "reconciliation_gap": ledger.final - ledger.initial - sum(total.values(), ZERO),
        "daily": daily,
    }


def analyze_run(
    run_id: int, cap: Decimal = DEFAULT_PARTICIPATION, release: str | None = None
) -> dict:
    ledger = repo.read_ledger(run_id)
    with warm_market(release) as (tag, db):
        bars = verified_market(db, ledger)
        audit(ledger, bars)
        cost = cost_scenarios(ledger, bars, cap)
        peers = repo.peers(db, ledger)
        exposure = repo.exposures(db, ledger, ledger.params["data_snapshot"]["symbols"])
        effects = attribution(ledger, bars, peers, exposure)
    return {
        "run_id": run_id,
        "warm_release": tag,
        "original_data_version": ledger.data_version,
        "original_code_version": ledger.code_version,
        "market_sha256": ledger.params["data_snapshot"]["sha256"],
        "research_only": True,
        "pit_verified": False,
        "fixed_fills": True,
        "original_fee_model": ledger.params["fee_model_version"],
        "recorded_return": ledger.total_return,
        "initial": ledger.initial,
        "final": ledger.final,
        "trade_count": len(ledger.fills),
        "cost": cost,
        "attribution": effects,
    }
