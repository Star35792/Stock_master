"""Fixed ETF controls. No stock selections, portfolio state, orders, storage or tuning."""

from collections import Counter
from datetime import date
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal as D, localcontext

from app.backtest.cash_fees import CashCosts, money, research_costs
from app.market.cash_trading import LOT, CashInstrument
from scripts.research import industry_etf_signals as signals

VERSION = "industry_etf_independent_checks_v1"
SIGNALS = "658c3f555b1096d8f4af55f5af4f31a9a911615c666e4973c775bbf800a0b93d"
BANDS = "c3203b0810d371db5b73f8f8d3091379c9756143b5ccbb38c4736d4e3dc428a0"
SLOT = D("6250.00")
COSTS = {
    "commission": CashCosts(impact_bps=D(0)),
    "base": research_costs(stress=False),
    "stress": research_costs(stress=True),
}
OPENINGS = ("inside", "upper", "lower", "suspended", "event", "resumed", "end")


def _plan(asset, day, close):
    """One independent lot, priced and reserved at the signal close. No future inputs."""
    high, low = asset.price_limits(close, signals.LIMIT)
    amounts = {
        name: -model.quote(asset, day, "buy", high, LOT).cash_change
        for name, model in COSTS.items()
    }
    return (high, low), amounts


def _open(m, limits, symbol, day, following, planned):
    """Classify the next session only after the signal-day reserve is final."""
    if following is None:
        return "end"
    key = symbol, following
    reason = None
    if key in m.suspended:
        reason = "suspended"
    elif key in m.events:
        reason = "event"
    elif (symbol, day) in m.suspended:
        reason = "resumed"
    if reason:
        if key in limits:
            raise ValueError("unexpected tradable event or suspension")
        return reason
    if limits.get(key) != planned:
        raise ValueError("next-session reference mismatch")
    up, down = planned
    opening = m.bars[key].open
    if not down <= opening <= up or opening % signals.TICK or down == up:
        raise ValueError("invalid next-session price")
    return "upper" if opening == up else "lower" if opening == down else "inside"


def _holding(m, symbol, start, end):
    """Close-to-close economic claims, no entries, reinvestment or trading charges."""
    initial, final = m.bars[symbol, start].close, m.bars[symbol, end].close
    unit, lot = D(1), D(LOT)
    paid = [D(0), D(0)]
    due = [D(0), D(0)]
    records = []
    for (ticker, effective), event in sorted(m.events.items()):
        if ticker != symbol or not start < effective <= end:
            continue
        if not (
            event.symbol == symbol and event.ex_date == effective
            and start <= event.record_date < effective
            and event.announced_date <= event.record_date
        ):
            raise ValueError("inconsistent distribution window")
        if event.kind == "cash_dividend":
            if (
                event.split_ratio != 1 or event.cash_per_share <= 0
                or not event.payment_date or event.payment_date < effective
            ):
                raise ValueError("unverified cash entitlement")
            credits = paid if event.payment_date <= end else due
            credits[0] += unit * event.cash_per_share
            credits[1] += money(lot * event.cash_per_share)
        else:
            ratio = event.split_ratio
            if event.cash_per_share or event.payment_date or not (
                event.kind == "split" and ratio > 1 and event.rounding == "exact"
                or event.kind == "merge" and 0 < ratio < 1 and event.rounding == "ceiling"
            ):
                raise ValueError("unverified conversion")
            unit *= ratio
            lot *= ratio
            if event.kind == "merge":
                lot = lot.to_integral_value(ROUND_CEILING)
            if lot != int(lot):
                raise ValueError("unexpected fractional holding")
        records.append([str(effective), event.kind, event.plan_sha256, event.source_sha256])

    def outcome(quantity, cost, index):
        value = quantity*final + paid[index] + due[index]
        return dict(
            final_units=str(quantity), cash_paid=str(paid[index]), cash_due=str(due[index]),
            initial_value=str(cost), economic_value=str(value),
            economic_return=str((value/cost-1).quantize(D("1e-10"), ROUND_HALF_UP)),
        )

    return dict(
        start_close_date=str(start), end_close_date=str(end), events=records,
        per_initial_unit=outcome(unit, initial, 0),
        per_initial_lot=outcome(lot, LOT*initial, 1),
    )


def _counts(openings, expected):
    if sum(openings.values()) != expected or not set(openings) <= set(OPENINGS):
        raise ValueError("incomplete ETF next-open attribution")
    return {key: openings[key] for key in OPENINGS}


def _profile(m, panel, limits, symbol, days, start):
    asset = CashInstrument(symbol, "domestic_equity_etf", m.sha256)
    if m.listings[symbol] > start:
        raise ValueError("fund not listed at comparison close")
    visible = positive = 0
    all_opens, positive_opens = Counter(), Counter()
    affordable, eligible, peaks = Counter(), Counter(), Counter()
    affordable_opens = {name: Counter() for name in COSTS}
    observations = []
    for i, day in enumerate(days):
        row = panel[day].get(symbol)
        if row is None:
            observations.append([str(day), None])
            continue
        if row.symbol != symbol or (symbol, day) in m.suspended:
            raise ValueError("inconsistent ETF signal")
        visible += 1
        trend = row.momentum > 0
        positive += trend
        planned, reserves = _plan(asset, day, m.bars[symbol, day].close)
        budget = {name: amount <= SLOT for name, amount in reserves.items()}
        for name, reserve in reserves.items():
            peaks[name] = max(peaks[name], reserve)
            affordable[name] += budget[name]
            eligible[name] += trend and budget[name]
        following = days[i+1] if i+1 < len(days) else None
        result = _open(m, limits, symbol, day, following, planned)
        all_opens[result] += 1
        if trend:
            positive_opens[result] += 1
            for name, permitted in budget.items():
                if permitted:
                    affordable_opens[name][result] += 1
        observations.append([
            str(day), trend, str(planned[0]), [str(x) for x in reserves.values()], result,
        ])
    scenarios = {}
    for name, counts in affordable_opens.items():
        total = eligible[name]
        if not 0 <= total <= min(positive, affordable[name]) <= visible:
            raise ValueError("inconsistent ETF affordability")
        scenarios[name] = dict(
            affordable_visible=affordable[name], affordable_positive=total,
            highest_reserve=str(peaks[name]) if visible else None,
            positive_affordable_next=_counts(counts, total),
        )
    return dict(
        industry=signals.INDUSTRIES[symbol], visible=visible, positive=positive,
        unavailable=len(days)-visible, visible_next=_counts(all_opens, visible),
        positive_next=_counts(positive_opens, positive), scenarios=scenarios,
        holding=_holding(m, symbol, start, days[-1]),
        observations_sha256=signals.digest(observations),
    )


def run(m):
    """Return a small JSON-compatible diagnostic for two predeclared windows."""
    panel, proof = signals.signals(m)
    limits = signals.bands(m)
    if (
        proof["signals_sha256"] != SIGNALS or proof["price_limits"]["bands_sha256"] != BANDS
        or list(panel) != list(m.days) or len(limits) != proof["price_limits"]["inferred"]
    ):
        raise ValueError("unreviewed ETF inputs")
    h1 = tuple(d for d in m.days if date(2026, 1, 1) <= d <= date(2026, 6, 30))
    previous = m.days[m.days.index(h1[0])-1]
    if previous != date(2025, 12, 31) or h1[-1] != date(2026, 6, 30):
        raise ValueError("invalid 2026 first-half boundaries")
    windows = {}
    with localcontext() as ctx:
        ctx.prec = 48
        for name, start, days in (("full", m.days[0], m.days), ("2026H1", previous, h1)):
            funds = {
                s: _profile(m, panel, limits, s, days, start) for s in signals.SYMBOLS
            }
            windows[name] = dict(
                start=str(days[0]), end=str(days[-1]), sessions=len(days), funds=funds,
            )
    if sum(v["visible"] for v in windows["full"]["funds"].values()) != proof["candidate_days"]:
        raise ValueError("ETF candidate count mismatch")
    return dict(
        version=VERSION, research_only=True, ex_post=True, pit_verified=False,
        actual_account_returns=False, survivorship_bias_resolved=False,
        tradability_verified=False, official_daily_bands=False,
        market_sha256=m.sha256, evidence_sha256=m.evidence_sha256,
        signals_sha256=SIGNALS, bands_sha256=BANDS, signal_version=proof["version"],
        cash_per_signal=str(SLOT), lot=LOT, fee_date="signal_date",
        costs={name: c.contract() for name, c in COSTS.items()},
        windows_sha256=signals.digest(windows), windows=windows,
    )
