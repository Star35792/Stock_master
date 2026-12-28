"""Main-board trailing cash distributions, admission order and within-seat weights."""

from collections import Counter, defaultdict
from datetime import timedelta
from decimal import Decimal as D
from fractions import Fraction

from scripts.research import (
    challenge_main_board_execution as execution,
    freeze_main_board as ranks,
    replay_dynamic_stock_pool as replay,
)

ARMS = ("trend", "entry", "weight", "both")
YEAR = timedelta(days=365)
UNIT = D(1)/8


def read_events(con, tape):
    """The settlement view starts too late. Pin the complete additional 365-day source."""
    start, end = tape[0][0]-YEAR, tape[-1][0]
    names = sorted({s for _, entries in tape for s, _ in entries})
    cur = con.execute("""
        SELECT symbol,ex_date,action_type,cash_dividend,bonus_share_ratio,transfer_share_ratio,
               rights_issue_ratio,rights_issue_price,split_ratio,source_name,id,record_date
        FROM market.corporate_action
        WHERE ex_date>? AND ex_date<=? AND symbol IN (SELECT unnest(?))
        ORDER BY ALL
    """, [start, end, names])
    entries = defaultdict(lambda: defaultdict(list))
    keys, rows = [f[0] for f in cur.description], cur.fetchall()
    for row in rows:
        entries[row[0]][row[1]].append(dict(zip(keys, row, strict=True)))
    return entries, replay.digest((start, end, names, rows))


def value(symbol, day, listed, events, price):
    """Use an exact per-share ratio. No event and an unknown event both leave the seat alone."""
    if not isinstance(price, D) or not price.is_finite() or price <= 0:
        raise ValueError("invalid close for distribution ratio")
    first = day-YEAR
    if not listed or listed > first:
        return None, "short_listing"
    cash = D()
    for ex_date, rows in events.items():
        if not first < ex_date <= day:
            continue
        if len(rows) != 1:
            return None, "ambiguous_day"
        row = rows[0]
        if row["symbol"] != symbol or row["ex_date"] != ex_date:
            raise ValueError("unbound historical cash action")
        amount = execution.pure_cash(rows)
        if amount is None or (row["record_date"] and row["record_date"] >= ex_date):
            return None, "unsupported_terms"
        cash += amount
    if not cash:
        return None, "no_observation"
    return Fraction(cash)/Fraction(price), "observed"


def observations(tape, universe, inputs, events):
    data, reasons, evidence = {}, Counter(), []
    for day, entries in tape:
        if day in data:
            raise ValueError("duplicate signal day")
        ranks.select(entries, ())
        seen = data[day] = {}
        for s, _ in entries:
            key = s, day
            bar = inputs.quotes.get(key)
            if (
                not universe.can_add(s, day, inputs.audit.status.get(key))
                or key in inputs.marks or key in inputs.suspended_days or not bar
                or (bar.symbol, bar.trade_date) != key or bar.adjust_type != "none"
                or bar.is_suspended or bar.quality_status != "trusted" or bar.is_suspect
            ):
                raise ValueError("candidate has no eligible observed close")
            ratio, status = value(
                s, day, universe.master[s].listed, events.get(s, {}), bar.close,
            )
            if ratio is not None:
                seen[s] = ratio
            reasons[status] += 1
            evidence.append((day, s, status, bar.close, str(ratio) if ratio is not None else None))
    return data, reasons, replay.digest(evidence)


def select(entries, previous, available):
    """Refresh only the known observations among new names. Never backfill unknown ones."""
    plain = ranks.select(entries, previous)
    candidates = [s for s, _ in entries]
    if not available.keys() <= set(candidates) or any(
        not isinstance(v, Fraction) or v <= 0 for v in available.values()
    ):
        raise ValueError("unexpected distribution observation")
    retained = [s for s in candidates if s in previous]
    new = [s for s in candidates if s not in previous]
    ranked = sorted((s for s in new if s in available), key=lambda s: -available[s])
    order = iter(ranked)
    updated = [next(order) if s in available else s for s in new]
    selected = tuple(sorted((retained+updated)[:ranks.SEATS]))
    if len(selected) != len(plain) or not set(retained) <= set(selected):
        raise ValueError("changed retention or number of seats")
    return selected


def weight(original, available):
    if any(v != UNIT for v in original.values()) or len(original) > 8:
        raise ValueError("expected equal active seats")
    known = [s for s in original if s in available]
    values = original.copy()
    for s in known:
        centered = sum(
            (available[s] > available[t]) - (available[s] < available[t]) for t in known
        )
        values[s] += D(centered)/128
    if (
        sum(values.values(), D()) != len(original)*UNIT
        or any(not D(9) <= w*128 <= D(23) for w in values.values())
    ):
        raise ValueError("cash signal changed budget")
    return values


def schedules(tape, scores):
    """Rebuild independent phase memory from the beginning of this account's own tape."""
    official = ranks.schedules(tape, 60)
    memory, result = {}, {}
    for i, (d, entries) in enumerate(tape):
        current = scores[d]
        chosen = select(entries, memory.get(i % 60, ()), current)
        memory[i % 60] = chosen
        plain = official[d]["trend"]
        alternative = ranks.allocate(entries, chosen)["trend"]
        result[d] = dict(
            trend=plain, entry=alternative, weight=weight(plain, current),
            both=weight(alternative, current),
        )
    return result
