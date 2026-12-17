"""Read-only cost sensitivities and Brinson-Hood-Beebower return attribution."""

from collections import defaultdict
from decimal import Decimal

from app.backtest.fees import A_SHARE_COST_V1, A_SHARE_COST_V2, build_fee_model
from app.repositories.backtest_diagnostics import Fill, Ledger
from app.repositories.portfolio_monitoring import open_days
from app.repositories.research_read import WarmResearchReadRepository
from app.services.backtest_snapshot import _build_market_snapshot

ZERO = Decimal(0)
MONEY_TOLERANCE = Decimal("0.0001")
FILL_TOLERANCE = Decimal("0.0000005")
# Fixed sensitivity, not an empirical calibration: 10 bp at 1% participation.
IMPACT_RATE = Decimal("0.01")
DEFAULT_PARTICIPATION = Decimal("0.01")


def verified_market(db, ledger: Ledger):
    p = ledger.params
    snapshot = p.get("data_snapshot", {})
    if (
        p.get("execution_adjust_type") != "none"
        or p.get("corporate_action_policy") != "reject"
        or snapshot.get("verification_status") != "verified"
        or snapshot.get("snapshot_version") != "trusted_market_slice_v1"
        or not snapshot.get("symbols")
        or not snapshot.get("sha256")
        or snapshot["sha256"] != snapshot.get("post_run_sha256")
    ):
        raise ValueError("Expected verified unadjusted fills and a reject corporate action policy")
    store = WarmResearchReadRepository(db)
    inputs = dict(symbols=snapshot["symbols"], start_date=ledger.start, end_date=ledger.end)
    bars = store.list_daily_bars(**inputs, adjust_type="none")
    actions = store.list_corporate_actions(**inputs)
    calendar = store.load_execution_calendar(**inputs)
    rebuilt = _build_market_snapshot(
        bars=bars,
        corporate_actions=actions,
        execution_calendar=calendar,
        **inputs,
    )
    if any(snapshot.get(k) != v for k, v in rebuilt.items()):
        raise ValueError("Market snapshot differs from the verified run")
    days = open_days(db, ledger.end, "SH", len(ledger.equity) + 1)
    if [d for d in days if d >= ledger.start] != [row[0] for row in ledger.equity]:
        raise ValueError("Missing or duplicate equity date")
    lookup = {(b.trade_date, b.symbol): b for b in bars}
    if len(lookup) != len(bars):
        raise ValueError("Duplicate market bar")
    return lookup


def _model(p: dict, version: str):
    rates = {}
    for key in (
        "commission_rate",
        "slippage_bps",
        "min_commission",
        "sell_stamp_duty_rate",
        "transfer_fee_rate",
        "exchange_fee_rate",
    ):
        if key not in p or p[key] is None:
            raise ValueError(f"Missing fee assumption: {key}")
        rates[key] = Decimal(str(p[key]))
        if not rates[key].is_finite() or rates[key] < 0:
            raise ValueError(f"Invalid fee assumption: {key}")
    if version == A_SHARE_COST_V2 and (
        p["fee_model_version"] != A_SHARE_COST_V2
        or p.get("stock_stamp_duty_rule") == "legal_20230828_v1"
    ):
        rates["sell_stamp_duty_rate"] = None
    return build_fee_model(fee_model_version=version, **rates)


def _reprice(model, fill: Fill, bar):
    return model.apply(
        reference_price=fill.reference,
        quantity=fill.quantity,
        side=fill.side,
        symbol=fill.symbol,
        security_type=bar.security_type,
        trade_date=fill.day,
    )


def _bar(bars, day, symbol):
    bar = bars.get((day, symbol))
    if not bar or bar.close <= 0 or bar.is_suspended or bar.security_type not in {"stock", "etf"}:
        raise ValueError(f"Missing or unusable price for {symbol} on {day}")
    return bar


def audit(ledger: Ledger, bars: dict) -> None:
    if ledger.initial <= 0 or not ledger.equity:
        raise ValueError("Missing equity history or starting balance")
    contract = ledger.params
    if contract.get("fee_model_version") not in (A_SHARE_COST_V1, A_SHARE_COST_V2):
        raise ValueError("Expected a recorded A-share cost contract")
    original = _model(contract, contract["fee_model_version"])
    positions = defaultdict(dict)
    trades = defaultdict(list)
    for day, symbol, quantity, price, value in ledger.positions:
        if (
            quantity <= 0
            or symbol in positions[day]
            or price != _bar(bars, day, symbol).close
            or abs(quantity * price - value) > MONEY_TOLERANCE
        ):
            raise ValueError(f"Invalid position {symbol} on {day}")
        positions[day][symbol] = quantity
    for fill in ledger.fills:
        trades[fill.day].append(fill)
    cash = ledger.initial
    held = defaultdict(int)
    for day, saved_cash, market, nav in ledger.equity:
        for fill in trades.pop(day, []):
            bar = _bar(bars, day, fill.symbol)
            if fill.quantity <= 0 or fill.reference != bar.open or bar.open <= 0:
                raise ValueError("Invalid quantity or execution reference")
            computed = _reprice(original, fill, bar)
            if (
                abs(fill.price - computed.fill_price) > FILL_TOLERANCE
                or abs(fill.fees - computed.total_fee) > FILL_TOLERANCE
            ):
                raise ValueError("Fill or fee differs from recorded assumptions")
            cash -= fill.signed_quantity * computed.fill_price + computed.total_fee
            held[fill.symbol] += fill.signed_quantity
            if held[fill.symbol] < 0 or abs(cash - fill.cash_after) > MONEY_TOLERANCE:
                raise ValueError(f"Invalid inventory or cash after fill on {day}")
        live = {s: q for s, q in held.items() if q}
        if live != positions.pop(day, {}):
            raise ValueError(f"Holdings differ from trades on {day}")
        value = sum((q * _bar(bars, day, s).close for s, q in live.items()), ZERO)
        if (
            nav <= 0
            or abs(saved_cash - cash) > MONEY_TOLERANCE
            or abs(market - value) > MONEY_TOLERANCE
            or abs(nav - cash - value) > MONEY_TOLERANCE
        ):
            raise ValueError(f"Equity mismatch on {day}")
    if positions or trades or ledger.equity[-1][3] != ledger.final:
        raise ValueError("Off-calendar rows or mismatched final equity")
    if (
        abs(ledger.total_return - (ledger.final / ledger.initial - 1))
        > Decimal("1e-10") + MONEY_TOLERANCE / ledger.initial
    ):
        raise ValueError("Unreconciled total return")


def impact_rate(participation: Decimal) -> Decimal:
    if not participation.is_finite() or participation < 0:
        raise ValueError("Invalid participation")
    return IMPACT_RATE * participation.sqrt()


def cost_scenarios(ledger: Ledger, bars: dict, cap: Decimal) -> dict:
    if not cap.is_finite() or not 0 < cap <= 1:
        raise ValueError("Participation cap must be in (0,1]")
    if not ledger.fills:
        return {"status": "no_trades"}
    gross = defaultdict(Decimal)
    for fill in ledger.fills:
        gross[fill.day, fill.symbol] += fill.quantity * fill.reference
    groups = []
    rates = {}
    for (day, symbol), amount in sorted(gross.items()):
        market = _bar(bars, day, symbol).amount
        if not market or market <= 0:
            return {"status": "insufficient_evidence", "missing_amount": [day, symbol]}
        participation = amount / market
        rates[day, symbol] = impact_rate(participation)
        groups.append(
            {
                "trade_date": day,
                "symbol": symbol,
                "gross": amount,
                "market_amount": market,
                "participation": participation,
                "exceeds_cap": participation > cap,
                "impact": amount * rates[day, symbol],
            }
        )
    peak = max(groups, key=lambda row: row["participation"])
    scenarios = {}
    for version in (A_SHARE_COST_V1, A_SHARE_COST_V2):
        model = _model(ledger.params, version)
        fees = slippage = impact = fee_delta = ZERO
        lowest = ledger.initial
        for fill in ledger.fills:
            result = _reprice(model, fill, bars[fill.day, fill.symbol])
            fees += result.total_fee
            slippage += result.slippage_cost
            fee_delta += result.total_fee - fill.fees
            impact += fill.reference * fill.quantity * rates[fill.day, fill.symbol]
            lowest = min(lowest, fill.cash_after - fee_delta - impact)
        before = ledger.final - fee_delta
        scenarios[version] = {
            "fees": fees,
            "slippage_in_fill": slippage,
            "incremental_impact": impact,
            "fixed_path_final": before,
            "stressed_final": before - impact,
            "stressed_return": (before - impact) / ledger.initial - 1,
            "minimum_stressed_cash": lowest,
            "funding_shortfall": lowest < 0,
        }
    return {
        "status": "ok",
        "model": "a_share_impact_v1",
        "coefficient": IMPACT_RATE,
        "cap": cap,
        "participation_basis": "gross_reference_over_full_day_amount",
        "linear_capacity": ledger.initial * cap / peak["participation"],
        "bottleneck": peak,
        "groups": groups,
        "scenarios": scenarios,
        "recorded_fees": sum(t.fees for t in ledger.fills),
    }
