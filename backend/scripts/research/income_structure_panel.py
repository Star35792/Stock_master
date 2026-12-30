"""Causal, unadjusted price/volume windows for current and former H candidates."""

import re
from collections import Counter, deque
from collections.abc import Mapping
from dataclasses import fields
from datetime import date
from hashlib import sha256
from operator import attrgetter
from types import MappingProxyType
from typing import NamedTuple

import duckdb

from app.factors import price_volume_structure as model
from scripts.research import income_demand as quotes, lake_market
from scripts.research.mixed_account_market import SAMPLE
from scripts.research.replay_dynamic_stock_pool import digest

VERSION, SNAPSHOT = "income_structure_v1", 131
WARM = model.LOOKBACK - 1
GAPS = {
    "outside_listing",
    "missing_status",
    "blocked_status",
    "missing_bar",
    "untrusted_bar",
    "infeasible_trades",
    "corporate_action",
}
SIGNALS = (
    "high_volume_stall",
    "quiet_pullback",
    "volume_breakout_20",
    "breakout_retest_5",
    "positive_fit",
    "negative_fit",
    "pullback_and_retest",
)
_values = attrgetter(*(f.name for f in fields(model.Structure)))


class StructureDay(NamedTuple):
    day: date
    start: date
    rows: Mapping[str, model.Structure | None]
    gaps: Mapping[str, str]
    input_sha256: str


def _stream(con, days, first):
    """One sorted pass. The left joins keep missing bars on the exchange calendar."""
    if not first:
        return
    cursor = con.execute(
        """
        WITH starts AS (SELECT unnest(?) AS symbol, unnest(?) AS since),
        calendar AS (SELECT unnest(?) AS trade_date),
        wanted AS (SELECT symbol,trade_date FROM starts JOIN calendar ON trade_date>=since),
        statuses AS (
            SELECT symbol,trade_date,list_sort(list((status,source_name,batch_id))) states
            FROM control.market.security_status_event JOIN starts USING(symbol)
            WHERE trade_date BETWEEN since AND ? GROUP BY symbol,trade_date
        ), events AS (
            SELECT symbol,ex_date AS trade_date,list_sort(list((id,action_type))) actions
            FROM market.corporate_action JOIN starts USING(symbol)
            WHERE ex_date BETWEEN since AND ? GROUP BY symbol,ex_date
        )
        SELECT w.symbol,w.trade_date,s.states,b.security_type,b.quality_status,b.is_suspect,
               b.is_suspended,b.source_name,b.selected_raw_id,b.open,b.high,b.low,b.close,
               b.volume,b.amount,e.actions
        FROM wanted w LEFT JOIN statuses s USING(symbol,trade_date)
        LEFT JOIN events e USING(symbol,trade_date)
        LEFT JOIN market.daily_bar b ON b.symbol=w.symbol AND b.trade_date=w.trade_date
             AND b.adjust_type='none' AND b.trade_date BETWEEN ? AND ?
        ORDER BY w.symbol,w.trade_date
        """,
        [
            list(first),
            [days[i] for i in first.values()],
            days,
            days[-1],
            days[-1],
            days[0],
            days[-1],
        ],
    )
    for batch in iter(lambda: cursor.fetchmany(4096), []):
        yield from batch


def _bar(row, catalog, seen):
    raw_id = row[8]
    if raw_id is not None:
        if type(raw_id) is not int or raw_id <= 0 or raw_id in seen:
            raise ValueError("invalid or reused structure source identity")
        seen.add(raw_id)
    _, error = quotes._observation(row[:-1], catalog)
    if error:
        return None, error
    if any(status != "normal" for status, *_ in row[2]):
        return None, "blocked_status"
    if row[-1]:
        return None, "corporate_action"
    return model.Bar(row[0], row[1], *row[10:14]), None


def _build(con, days, first):
    quotes.scope.verify_days(con, days)
    catalog = quotes.scope.catalog(con)
    if catalog.sha256 != quotes.CATALOG:
        raise ValueError("changed structure security catalog")
    rows = {d: {} for d in days[WARM:]}
    gaps = {d: {} for d in rows}
    hashes = {d: sha256() for d in rows}
    source, seen = _stream(con, days, first), set()
    for s in sorted(first):
        window = deque(maxlen=model.LOOKBACK)
        # first[s] indexes the menu calendar, so it starts WARM sessions earlier in days.
        for i in range(first[s], len(days)):
            day = days[i]
            row = next(source, None)
            if row is None or row[:2] != (s, day):
                raise ValueError("duplicate or misaligned structure quote")
            window.append((*_bar(row, catalog, seen), digest(row)))
            if len(window) < model.LOOKBACK:
                continue
            bars, errors, receipts = zip(*window, strict=True)
            hashes[day].update("".join(receipts).encode("ascii"))
            error = next((e for e in errors if e), None)
            if error:
                rows[day][s] = None
                gaps[day][s] = error
                continue
            item = model.measure(bars, sessions=days[i - WARM : i + 1], trade_date=day)
            if item is None:
                raise ValueError("missing structure for a complete window")
            rows[day][s] = item
    if next(source, None) is not None:
        raise ValueError("extra structure quote")
    return MappingProxyType(
        {
            d: StructureDay(
                d, days[i], MappingProxyType(r), MappingProxyType(gaps[d]), hashes[d].hexdigest()
            )
            for i, (d, r) in enumerate(rows.items())
        }
    )


def _contract():
    return dict(
        version=VERSION,
        model=model.VERSION,
        snapshot=SNAPSHOT,
        release=lake_market.src.TAG,
        catalog=quotes.CATALOG,
        lookback=model.LOOKBACK,
        research_only=True,
        pit_verified=False,
        automatic_promotion=False,
    )


def _counts():
    return dict(
        observations=0, evaluated=0, missing=0, reasons=Counter(), signals=dict.fromkeys(SIGNALS, 0)
    )


def _names(day, menu):
    names = quotes._symbols(menu)
    if menu.day != day or len(names) > 16 or len(names) != len(set(names)):
        raise ValueError("invalid H shortlist or date")
    return names


def _summary(daily, menus):
    days = list(menus)
    if not days or days != sorted(set(days)) or list(daily) != days:
        raise ValueError("misaligned structure calendar")
    known, sources, signals = set(), [], []
    tracked, candidates = _counts(), _counts()
    for i, d in enumerate(days):
        menu, item = menus[d], daily[d]
        names = _names(d, menu)
        current = set(names)
        known.update(current)
        if (
            item.day != d
            or item.start >= d
            or (i >= WARM and item.start != days[i - WARM])
            or item.rows.keys() != known
            or not item.gaps.keys() <= known
            or not re.fullmatch("[0-9a-f]{64}", item.input_sha256)
        ):
            raise ValueError("inconsistent structure scope, source or window")
        values = []
        for s, value in item.rows.items():
            reason = item.gaps.get(s)
            if (
                (value is None) != (s in item.gaps)
                or (value is None and reason not in GAPS)
                or (value is not None and not isinstance(value, model.Structure))
            ):
                raise ValueError("inconsistent structure observation")
            values.append((s, reason, None if value is None else _values(value)))
            for count in (tracked, candidates) if s in current else (tracked,):
                count["observations"] += 1
                if reason:
                    count["missing"] += 1
                    count["reasons"][reason] += 1
                else:
                    count["evaluated"] += 1
                    events = count["signals"]
                    events["high_volume_stall"] += value.high_volume_stall
                    events["quiet_pullback"] += value.quiet_pullback
                    events["volume_breakout_20"] += value.volume_breakout_20
                    events["breakout_retest_5"] += value.breakout_retest_5
                    events["positive_fit"] += value.signed_r2_20 > 0
                    events["negative_fit"] += value.signed_r2_20 < 0
                    events["pullback_and_retest"] += (
                        value.quiet_pullback and value.breakout_retest_5
                    )
        sources.append((d, item.start, names, item.input_sha256))
        signals.append((d, names, digest(values)))
    for group in (tracked, candidates):
        group["reasons"] = dict(group["reasons"])
    proof = dict(
        **_contract(),
        sessions=len(days),
        symbols=len(known),
        tracked=tracked,
        candidates=candidates,
        input_sha256=digest(sources),
        signal_sha256=digest(signals),
    )
    return dict(proof, proof_sha256=digest(proof))


def validate_proof(proof):
    """Offline coverage and receipt checks. Missing reasons count the first gap per window."""
    try:
        days, n = proof["sessions"], proof["symbols"]
        all_rows, picks = proof["tracked"], proof["candidates"]
        contract = _contract()
        if (
            any(type(proof[k]) is not type(v) or proof[k] != v for k, v in contract.items())
            or type(days) is not int
            or days != SAMPLE
            or type(n) is not int
            or not 0 <= n <= picks["observations"] <= min(days * 16, all_rows["observations"])
            or all_rows["observations"] > n * days
            or any(
                not re.fullmatch("[0-9a-f]{64}", proof[h])
                for h in ("input_sha256", "signal_sha256")
            )
            or proof["proof_sha256"]
            != digest({k: v for k, v in proof.items() if k != "proof_sha256"})
        ):
            raise ValueError("invalid structure proof")
        for group in (all_rows, picks):
            reasons, events = group["reasons"], group["signals"]
            seen, ok, missing = group["observations"], group["evaluated"], group["missing"]
            if (
                any(
                    type(v) is not int or v < 0
                    for v in (seen, ok, missing, *reasons.values(), *events.values())
                )
                or ok + missing != seen
                or sum(reasons.values()) != missing
                or not reasons.keys() <= GAPS
                or set(events) != set(SIGNALS)
                or any(v > ok or v > all_rows["signals"][k] for k, v in events.items())
                or any(v > all_rows["reasons"].get(k, 0) for k, v in reasons.items())
                or ok > all_rows["evaluated"]
                or events["positive_fit"] + events["negative_fit"] > ok
                or not events["quiet_pullback"] + events["breakout_retest_5"] - ok
                <= events["pullback_and_retest"]
                <= min(events["quiet_pullback"], events["breakout_retest_5"])
            ):
                raise ValueError("inconsistent structure coverage")
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("malformed structure proof") from exc


def verify(daily, proof, menus):
    validate_proof(proof)
    if _summary(daily, menus) != proof:
        raise ValueError("structure signals differ from frozen receipt")


def prepare(history, menus):
    if lake_market._active.get() != SNAPSHOT:
        raise ValueError("requires the frozen structure snapshot")
    days = list(history.days[-(len(menus) + WARM) :])
    if len(menus) != SAMPLE or list(menus) != days[WARM:]:
        raise ValueError("missing structure prehistory or changed menu dates")
    first = {}
    for i, (day, menu) in enumerate(menus.items()):
        for s in _names(day, menu):
            first.setdefault(s, i)
    with duckdb.connect(
        config={
            "threads": 2,
            "memory_limit": "2GB",
            "max_temp_directory_size": "0B",
        }
    ) as con:
        if not lake_market.install(con, lake_market.src.TAG):
            raise ValueError("missing structure snapshot views")
        daily = _build(con, days, first)
    proof = _summary(daily, menus)
    validate_proof(proof)
    return daily, proof
