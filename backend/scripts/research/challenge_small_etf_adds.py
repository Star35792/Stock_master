"""Compare the predeclared small-increase rule with exact cash and order replays."""

import json
from collections import Counter
from dataclasses import replace
from decimal import ROUND_DOWN, Decimal as D
from pathlib import Path

from scripts.research import (
    challenge_small_etf_cadence as cadence,
    small_etf_account as book,
    small_etf_controls as c,
    small_etf_market as m,
)

REFERENCES = {
    "full": (
        "20261228-0757-etf-cad-fees.json",
        "b64e19b9d22ec9f33efb4e4448358bd8dcec3ea173c256236b4c40de6f8f156b",
    ),
    "fresh": (
        "20261228-0757-etf-fresh-fees.json",
        "be1bb483d0e51ac49ed6182a40214339367244d8a0aa567832220d742d31ff38",
    ),
}
BASIS = D("0.0015")
RECENT = 240
RULES = (c.DYNAMIC, "slow")


class FilteredEngine(book.FundEngine):
    """Remove small increases, leaving the other orders of that same review untouched."""

    def run(self, **kwargs):
        self.unused = Counter()
        return super().run(**kwargs)

    def _freeze_opening_order(
        self, signal, execution_date, close_bar, equity, held, cash, *, price_tick,
        stress_budget=None,
    ):
        d = signal.signal_date
        available = cash - self.unused[d]
        if available < 0 or stress_budget is not None or self.lot_size != m.LOT:
            raise ValueError("unsupported small-increase budget")
        original = super()._freeze_opening_order(
            signal, execution_date, close_bar, equity, held, available, price_tick=price_tick,
        )
        if held > 0 and original.quantity_delta > 0:
            close = close_bar.close
            wanted = self._round_lot(equity*signal.target_weight/close)-held
            if wanted*close*BASIS < book.MINIMUM:
                # The engine subtracts the actual reservation after this call. Do not
                # use a cancelled reservation to upsize the next leg at this close.
                self.unused[d] += original.reserved_cash
                return replace(
                    original, quantity_delta=0, buy_price_ceiling=None, reserved_cash=D(),
                )
        return original


class FilteredLeg(book.Leg):
    """Rebuild each order without reading the engine's unused-cash accumulator."""

    def lock(self, order, weight, equity, close, available, bps):
        added = int(weight*equity/(close*m.LOT))*m.LOT - self.quantity
        if self.quantity <= 0 or added <= 0 or added*close*15 >= book.MINIMUM*10000:
            return super().lock(order, weight, equity, close, available, bps)
        ceiling = (close*D("1.10")).quantize(book.TICK, rounding=ROUND_DOWN)
        for quantity in range(added, 0, -m.LOT):
            amount = quantity*ceiling
            fee = max(book.MINIMUM, book.money(amount*book.RATE))
            reserve = amount + fee + book.money(amount*bps/10000)
            if reserve <= available:
                if (
                    order.quantity_delta or order.buy_price_ceiling is not None
                    or order.reserved_cash
                ):
                    raise ValueError("small increase should be absent")
                original = replace(
                    order, quantity_delta=quantity, buy_price_ceiling=ceiling,
                    reserved_cash=reserve,
                )
                used = super().lock(original, weight, equity, close, available, bps)
                self.stats["orders"] -= 1
                self.stats["skipped"] += 1
                self.stats["skipped_value"] += quantity*close
                return used
        # A wholly unaffordable increase keeps its zero-quantity buy ceiling.
        self.stats["unaffordable_small"] += 1
        return super().lock(order, weight, equity, close, available, bps)


def load(root, section):
    name, sha = REFERENCES[section]
    previous = c.read_archive((root/name).read_bytes(), sha)
    if (
        previous["fresh_start"] != (section == "fresh") or previous["plan"] != c.EXPECTED
        or previous["reference_sha256"] != c.CHECKSUM
        or any(previous[k] != v for k, v in c.mix.PROOF.items())
    ):
        raise ValueError("changed fee control or input data")
    return previous["groups"]


def ticket(t, raw, first):
    """One reproducible historical example. Include initially unaffordable targets."""
    day = t.signals[0].signal_date
    i = t.days.index(day)
    if i+1 >= len(t.days):
        raise ValueError("no opening after first decision")
    by_symbol = {x.symbol: x for x in raw.trades if x.signal_date == day}
    if any(x.side != "buy" or x.trade_date != t.days[i+1] for x in by_symbol.values()):
        raise ValueError("invalid first opening")
    rows = {}
    for order in first:
        s = order.symbol
        signal = next(x for x in t.signals if x.symbol == s and x.signal_date == day)
        trade = by_symbol.get(s)
        amount = trade.fill_price*trade.quantity if trade else D()
        rows[s] = dict(
            weight=signal.target_weight, close=t.bars[s][i].close,
            intended=order.quantity_delta, ceiling=order.buy_price_ceiling,
            reserve=order.reserved_cash, open=t.bars[s][i+1].open,
            filled=trade.quantity if trade else 0, notional=amount,
            commission=max(book.MINIMUM, book.money(amount*book.RATE)) if trade else D(),
            impact=book.money(amount*book.MODES[t.mode][0]/10000),
        )
    paid = sum(z["notional"]+z["commission"]+z["impact"] for z in rows.values())
    reserved = sum(z["reserve"] for z in rows.values())
    remaining = raw.equity_curve[i+1].cash
    if paid > reserved or reserved > m.CASH or remaining != m.CASH-paid:
        raise ValueError("inconsistent initial cash")
    return dict(
        decision=day, opening=t.days[i+1], rows=rows, reserved=reserved, remaining=remaining,
    )


def replay(t, *, candidate, expected, keep, shadow, example):
    if candidate:
        raw = book.execute(t, engine_type=FilteredEngine)
        legs, copied = book.reconcile(t, raw, leg_type=FilteredLeg)
    else:
        raw = book.execute(t)
        legs, copied = book.reconcile(t, raw, shadow=shadow)
    result, first = cadence.describe(
        t, raw, legs, copied, keep=keep, isolate=shadow, fresh=False,
    )
    if expected is not None:
        control = {k: result[k] for k in expected}
        if json.loads(json.dumps(control, default=str)) != expected:
            raise ValueError("prior fee experiment did not reproduce")
    # Original full/fresh summaries and their monthly paths already have a unique source.
    # Store absent leg details only, plus the terms needed to reconstruct a paired result.
    if expected is not None:
        result = {k: v for k, v in result.items() if k not in expected}
    result.pop("sizing", None)
    result.update(
        cost_by_fund={s: v["commission"] + v["impact"] for s, v in legs.items()},
        skipped={s: v["skipped"] for s, v in legs.items()},
        rejected_small=sum(v["unaffordable_small"] for v in legs.values()),
        skipped_value=sum(v["skipped_value"] for v in legs.values()),
    )
    if example:
        result["ticket"] = ticket(t, raw, first)
    return result, first


def pair(t, rule, *, expected=None, sample=False):
    dynamic = rule == c.DYNAMIC
    keep = t.days[0] == m.MATCHED and len(t.days) == 2185 and t.mode in cadence.PRIMARY
    shadow = dynamic and expected is not None and "shadow" in expected
    prior, first = replay(
        t, candidate=False, expected=expected, keep=keep and not dynamic, shadow=shadow,
        example=sample,
    )
    new, other = replay(
        t, candidate=True, expected=None, keep=keep, shadow=False, example=False,
    )
    if first != other:
        raise ValueError("changed initial purchases")
    baseline = {**(expected or {}), **prior}
    saved = D(baseline["friction"])-new["friction"]
    delta = new["final"]-D(baseline["final"])
    by_fund = {
        s: new["pnl"][s]+new["cost_by_fund"][s]
        - D(baseline["pnl"][s])-prior["cost_by_fund"][s] for s in m.SYMBOLS
    }
    if (
        sum(by_fund.values())+saved != delta
        or sum(prior["cost_by_fund"].values()) != D(baseline["friction"])
        or sum(new["cost_by_fund"].values()) != new["friction"]
    ):
        raise ValueError("unreconciled holding and fee change")
    return dict(
        control=prior, filtered=new, saved=saved, net_delta=delta, holdings_delta=by_fund,
        drawdown_improvement=new["drawdown"]-D(baseline["drawdown"]),
    )


def cohort(data, weights, section, start, previous=None):
    full = section == "full"
    fresh = section == "fresh"
    spans = (
        [(a, b, 0) for a, b in c.fresh_periods(data, start)] if fresh
        else [(start, m.END, i) for i in range(c.STEP)]
    )
    paths = []
    for j, (a, b, i) in enumerate(spans):
        observed = previous[j] if previous is not None else None
        first = data.days[data.days.index(a)+i]
        if observed is not None and (
            first.isoformat() != observed["first"]
            or (fresh and b.isoformat() != observed["end"])
            or (full and i != observed["offset"])
        ):
            raise ValueError("unexpected cohort date")
        accounts = {}
        for mode in (book.MODES if full else cadence.PRIMARY):
            t = c.period(data, weights, a, mode, b)
            if not full and len(t.days) != (c.mix.WINDOW if fresh else RECENT):
                raise ValueError("wrong fresh window")
            rows = {}
            for rule in RULES:
                expected = observed["accounts"][mode][rule] if observed else None
                sample = not i and section == "recent" and mode == "base" and rule == c.DYNAMIC
                rows[rule] = pair(
                    c.schedule(t, weights, i, rule), rule, expected=expected, sample=sample,
                )
            accounts[mode] = rows
        paths.append(dict(start=a, end=b, first=first, offset=i, accounts=accounts))
    return paths


def run(root=Path("data/backtests")):
    data, weights, evidence, _ = c.source()
    groups = {}
    for section in REFERENCES:
        previous = load(root, section)
        groups[section] = {
            label: cohort(data, weights, section, start, previous[label])
            for label, start in c.mix.STARTS.items()
        }
    groups["recent"] = cohort(data, weights, "recent", data.days[-RECENT])
    return dict(
        **evidence, references=REFERENCES, initial_cash=m.CASH, lot=m.LOT,
        commission_rate=book.RATE, minimum_commission=book.MINIMUM,
        test_rate=BASIS, modes=book.MODES, groups=groups,
    )


if __name__ == "__main__":
    print(json.dumps(run(), default=str, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
