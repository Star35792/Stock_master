"""Independent reconstruction of the three filters from dated unadjusted market records."""

from collections import Counter
from decimal import ROUND_HALF_UP, Decimal as D
from pathlib import Path

from scripts.research import liquidity_factors as trial, liquidity_verify as verify

sim, run, ex = trial.sim, trial.run, trial.ex
UNIT = D("0.0000000001")


def independently_passes(rule, values):
    m60, m20, rev, pressure = values
    return {"R": rev > 0, "T": m60 > m20, "C": pressure <= 0}[rule]


def measures(dates, i, prices, actions, symbol):
    """Compound daily total returns only across the interval in question."""
    if i < 60:
        raise ValueError("insufficient observations")
    bars = [prices[symbol, d] for d in dates[i-60:i+1]]
    if len(bars) != 61 or any(min(x) <= 0 for x in bars):
        raise ValueError("incomplete price or volume history")
    growth = D(1)
    rates = {}
    for lag in range(1, 61):
        today = dates[i-lag+1]
        close, prev = bars[-lag][0], bars[-lag-1][0]
        adjustment = actions.get((symbol, today))
        if adjustment is not None:
            cash, bonus, transfer, rights, offer, split, kind = adjustment
            if (split or (rights and (not offer or offer <= 0))
                    or kind not in ("cash_dividend", "bonus_share", "mixed", "rights_issue")):
                raise ValueError("unsupported corporate action in observed interval")
            prev = (prev-cash+rights*offer)/(1+bonus+transfer+rights)
        growth *= close/prev
        if lag in (5, 20, 60):
            rates[lag] = growth-1
    volume = bars[-1][1]*D(20)/sum(q[1] for q in bars[-21:-1])-1
    direct = rates[60], rates[20], -rates[5], volume
    return tuple(v.quantize(UNIT, rounding=ROUND_HALF_UP) for v in direct)


def facts(con, symbols, days):
    ids = [symbols, days[0], days[-1]]
    prices, actions = {}, {}
    for s, d, close, volume in con.execute("""
        SELECT symbol,trade_date,close,volume FROM market.daily_bar
        WHERE symbol IN (SELECT unnest(?)) AND trade_date BETWEEN ? AND ?
            AND adjust_type='none' AND quality_status='trusted' AND is_suspended IS FALSE
            AND NOT coalesce(is_suspect,false) AND security_type='stock'
            AND close>0 AND open>0 AND amount>0 AND volume>0
    """, ids).fetchall():
        if (s, str(d)) in prices:
            raise ValueError("ambiguous market prices")
        prices[s, str(d)] = close, D(volume)
    for s, d, *values in con.execute("""
        SELECT symbol,ex_date,cash_dividend,bonus_share_ratio,transfer_share_ratio,
               rights_issue_ratio,rights_issue_price,split_ratio,action_type
        FROM market.corporate_action
        WHERE symbol IN (SELECT unnest(?)) AND ex_date BETWEEN ? AND ?
    """, ids).fetchall():
        if (s, str(d)) in actions:
            actions[s, str(d)] = (D(), D(), D(), D(), D(), 1, "ambiguous")
        else:
            actions[s, str(d)] = tuple(v or D() for v in values)
    return prices, actions


def reconstruct(con, evidence):
    days = list(map(str, sim.screen.calendar(con)))
    if [x[0] for x in evidence] != days[sim.screen.HISTORY:]:
        raise ValueError("changed feature calendar")
    all_symbols = sorted({s for _, rows in evidence for s in rows})
    prices, actions = facts(con, all_symbols, days)
    direct, counts = {}, Counter()
    for i, (d, rows) in enumerate(evidence, start=sim.screen.HISTORY):
        direct[d] = {}
        for symbol, signal in rows.items():
            target = tuple(map(D, signal))
            values = measures(days, i, prices, actions, symbol)
            if (len(target) != 4
                    or any(abs(x-y) > UNIT for x, y in zip(target, values, strict=True))
                    or any(independently_passes(k, values) != independently_passes(k, target)
                           for k in trial.RULES)):
                raise ValueError(f"factor discrepancy {symbol} {d} {target} {values}")
            counts["ticks"] += sum(x != y for x, y in zip(target, values, strict=True))
            counts["observed"] += 1
            direct[d][symbol] = values
    return direct, counts


def queues(r):
    return {event[1]: event[2] for event in r["trace"]["events"] if event[0] == "screen"}


def audit_queues(rows, direct):
    checked = Counter()
    for fee in ("F", "base"):
        for u in trial.POOLS:
            broad, shock = (queues(rows[k+u, False, fee, 0]) for k in "BL")
            if broad.keys() != shock.keys():
                raise ValueError("anchor schedules disagree")
            for j in trial.RULES:
                records = {k: queues(rows[k+u+j, False, fee, 0]) for k in "BLM"}
                if any(s.keys() != broad.keys() for s in records.values()):
                    raise ValueError("incomplete decisions")
                for day, group in broad.items():
                    if not set(shock[day]) <= set(group):
                        raise ValueError("different base samples")
                    alone = [s for s in group if independently_passes(j, direct[day][s])]
                    joint = [s for s in shock[day] if s in alone]
                    expected = {"B": alone, "L": joint, "M": shock[day][:len(joint)]}
                    for k, result in records.items():
                        if result[day] != expected[k]:
                            raise ValueError(f"wrong filter or match {k+u+j} {day}")
                        checked["decisions"] += 1
                        checked["candidates"] += len(result[day])
                        checked["empty"] += not result[day]
    return checked


def inspect(path, checksum):
    data = Path("data").resolve(strict=True)
    doc, periods, _ = verify.load(path, checksum, trial)
    evidence = doc["factors"]["readings"]
    if (ex.digest(evidence) != doc["factors"]["readings_sha256"]
            or sim.screen.sealed(data) != doc["source"]):
        raise ValueError("different market or signal ledger")
    with sim.screen.connect(data) as con:
        direct, counts = reconstruct(con, evidence)
    counts.update(audit_queues(periods[0], direct))
    if sim.screen.sealed(data) != doc["source"]:
        raise ValueError("source drift")
    return dict(
        research_only=True, accounts=checksum, evidence=doc["factors"]["readings_sha256"],
        counts=counts, independent_sha256=ex.digest(direct),
    )
