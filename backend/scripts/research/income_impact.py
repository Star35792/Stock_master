"""Frozen, close-only impact evidence and the two matched H exit policies."""

import re
from collections import Counter, defaultdict
from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from types import MappingProxyType
from typing import NamedTuple

import duckdb

from app.strategies.income_impact import BLOCK, WINDOW, Gap, Quote, Review, reviews
from scripts.research import income_demand as quotes, lake_market
from scripts.research.mixed_account_market import SAMPLE
from scripts.research.pure_stock_signals import Signals
from scripts.research.replay_dynamic_stock_pool import digest

NAME = "exit_income_impact"
CONTROL = "exit_income_move"
ARMS = (NAME, CONTROL)
SNAPSHOT = 131
VERSION = "impact_60_asof_v1"
ERRORS = {
    "outside_listing",
    "missing_status",
    "blocked_status",
    "missing_bar",
    "untrusted_bar",
    "infeasible_trades",
    "unsupported_action",
}


class Observation(NamedTuple):
    quote: Quote | None
    error: str | None
    review: Review | Gap


class ImpactDay(NamedTuple):
    day: date
    start: date | None
    rows: Mapping[str, Observation]
    input_sha256: str


def _names(menu):
    return tuple(p.symbol for p in menu.close["income"])


def _cash(events):
    # The archived ledger uses the previous close as record date only where both
    # settlement dates are absent. Never infer cash from a mixed or overlapping event.
    if not events:
        return Decimal()
    if len(events) != 1:
        return None
    pk, kind, cash, source, *other = events[0]
    if (
        type(pk) is not int
        or pk <= 0
        or kind != "cash_dividend"
        or not isinstance(cash, Decimal)
        or not cash.is_finite()
        or cash <= 0
        or not (source or "").strip()
        or any(other)
    ):
        return None
    return cash


def _inputs(con, days, keys):
    """Reuse the calendar, security, raw identity, trading and OHLC checks of the panel."""
    rows, errors, evidence = quotes._inputs(con, days, keys)
    if not keys:
        return {}, errors, evidence
    params = [sorted({s for s, _ in keys}), days[0], days[-1]]
    # The entry panel recognizes ST trading. This exit comparison requires normal status.
    abnormal = set(
        con.execute(
            """
            SELECT symbol,trade_date FROM control.market.security_status_event
            WHERE symbol IN (SELECT unnest(?)) AND trade_date BETWEEN ? AND ?
              AND status IN ('st','star_st')
            """,
            params,
        ).fetchall()
    )
    actions = defaultdict(list)
    for s, d, *event in con.execute(
        """
        SELECT symbol,ex_date,id,action_type,cash_dividend,source_name,
               bonus_share_ratio,transfer_share_ratio,rights_issue_ratio,rights_issue_price,
               split_ratio,record_date,payment_date
        FROM market.corporate_action
        WHERE symbol IN (SELECT unnest(?)) AND ex_date BETWEEN ? AND ? ORDER BY ALL
        """,
        params,
    ).fetchall():
        if (s, d) in evidence:
            actions[s, d].append(event)
    # A missing amount only precludes the return ending that day. A verified initial
    # close can still anchor the following 60 complete trades, in both arms.
    anchors = {}
    if "infeasible_trades" in errors.values():
        for s, d, price in con.execute(
            """
            SELECT symbol,trade_date,close FROM market.daily_bar
            WHERE symbol IN (SELECT unnest(?)) AND trade_date BETWEEN ? AND ?
              AND adjust_type='none' AND (volume IS NULL OR amount IS NULL)
              AND low>0 AND close BETWEEN low AND high AND open BETWEEN low AND high
            """,
            params,
        ).fetchall():
            if errors.get((s, d)) == "infeasible_trades":
                anchors[s, d] = quotes._whole(price, 100)
    inputs = {}
    for key in keys:
        s, day = key
        events = actions.get(key)
        cash = _cash(events)
        if events:
            evidence[key] = digest((evidence[key], events))
        if key in abnormal:
            errors[key] = "blocked_status"
        elif cash is None:
            errors[key] = "unsupported_action"
        elif key not in errors:
            row = rows[s][day]
            inputs[key] = Quote(row.close_fen, row.amount_fen, cash)
        elif anchors.get(key):
            inputs[key] = Quote(anchors[key], None, cash)
    return inputs, errors, evidence


def prepare(history, menus):
    """A name is tracked from the first possible opening, even after leaving the queue."""
    if lake_market._active.get() != SNAPSHOT:
        raise ValueError("requires the frozen impact snapshot")
    days = list(menus)
    if not days or days != list(history.days[-len(days) :]) or days != sorted(set(days)):
        raise ValueError("inconsistent impact calendar")
    first = {}
    for i, day in enumerate(days):
        for s in _names(menus[day]):
            first.setdefault(s, i + 1)
    keys = [(s, d) for s in sorted(first) for d in days[first[s] :]]
    with duckdb.connect(
        config={
            "threads": 2,
            "memory_limit": "2GB",
            "max_temp_directory_size": "0B",
        }
    ) as con:
        if not lake_market.install(con, lake_market.src.TAG):
            raise ValueError("missing impact snapshot views")
        inputs, errors, evidence = _inputs(con, days, keys)
    rows = {d: {} for d in days}
    for s in sorted(first):
        dates = days[first[s] :]
        series = [inputs.get((s, d)) for d in dates]
        for d, point, review in zip(dates, series, reviews(series), strict=True):
            rows[d][s] = Observation(point, errors.get((s, d)), review)
    daily = MappingProxyType(
        {
            d: ImpactDay(
                d,
                days[i - WINDOW] if i >= WINDOW else None,
                MappingProxyType(rows[d]),
                digest([(s, evidence[s, d]) for s in rows[d]]),
            )
            for i, d in enumerate(days)
        }
    )
    return daily, _summary(daily, menus)


def _contract():
    return dict(
        version=VERSION,
        snapshot=SNAPSHOT,
        release=lake_market.src.TAG,
        catalog=quotes.CATALOG,
        research_only=True,
        automatic_promotion=False,
        pit_verified=False,
        window=WINDOW,
        block=BLOCK,
    )


def _summary(daily, menus):
    days = list(menus)
    if not days or list(daily) != days or days != sorted(set(days)):
        raise ValueError("misaligned impact calendar")
    errors, gaps = Counter(), Counter()
    first = {}
    hashes = []
    seen = evaluated = negative = impact = move = both = 0
    for i, d in enumerate(days):
        menu, item = menus[d], daily[d]
        names = _names(menu)
        if (
            d != menu.day
            or d != item.day
            or getattr(menu, "impact", item) != item
            or item.start != (days[i - WINDOW] if i >= WINDOW else None)
            or item.rows.keys() != first.keys()
            or len(names) != len(set(names))
            or len(names) > 16
            or not re.fullmatch("[0-9a-f]{64}", item.input_sha256)
        ):
            raise ValueError("misaligned impact day, scope or source")
        for s, (quote, error, review) in item.rows.items():
            seen += 1
            if (
                (quote is None or quote.amount_fen is None) != bool(error)
                or (review == Gap.WARMUP) != (i < first[s] + WINDOW)
                or (error and (error not in ERRORS or review not in (Gap.WARMUP, Gap.MISSING)))
            ):
                raise ValueError("inconsistent impact history")
            if error:
                errors[error] += 1
            if isinstance(review, Gap):
                gaps[review.value] += 1
                continue
            evaluated += 1
            negative += review.gross < 1
            impact += review.impact
            move += review.move
            both += review.impact and review.move
        hashes.append((d, names, item.input_sha256, digest(tuple(item.rows.items()))))
        for s in names:
            first.setdefault(s, i + 1)
    return dict(
        **_contract(),
        sessions=len(days),
        symbols=len(first),
        observations=seen,
        reasons=dict(errors),
        gaps=dict(gaps),
        evaluated=evaluated,
        negative=negative,
        impact=impact,
        move=move,
        both=both,
        input_sha256=digest([r[:3] for r in hashes]),
        signal_sha256=digest(hashes),
    )


def verify(daily, proof, menus):
    if digest(_summary(daily, menus)) != digest(proof):
        raise ValueError("impact observations differ from frozen receipt")


def validate_proof(proof):
    """Verify compact receipt identities offline without rebuilding market data."""
    contract = _contract()
    counts = (
        "sessions",
        "symbols",
        "observations",
        "evaluated",
        "negative",
        "impact",
        "move",
        "both",
    )
    hashes = ("input_sha256", "signal_sha256")
    if (
        not isinstance(proof, dict)
        or set(proof) != {*contract, *counts, *hashes, "gaps", "reasons"}
        or any(proof[k] != v or type(proof[k]) is not type(v) for k, v in contract.items())
        or any(
            not isinstance(proof[k], str) or not re.fullmatch("[0-9a-f]{64}", proof[k])
            for k in hashes
        )
        or any(type(proof[k]) is not int or proof[k] < 0 for k in counts)
        or any(not isinstance(proof[k], dict) for k in ("gaps", "reasons"))
    ):
        raise ValueError("invalid impact evidence")
    gaps, reasons = proof["gaps"], proof["reasons"]
    n, a, b, both = proof["observations"], proof["impact"], proof["move"], proof["both"]
    warmup, missing = gaps.get("warmup", 0), gaps.get("missing", 0)
    if (
        proof["sessions"] != SAMPLE
        or proof["symbols"] > 16 * SAMPLE
        or n > proof["symbols"] * (SAMPLE - 1)
        or not gaps.keys() <= set(Gap)
        or not reasons.keys() <= ERRORS
        or any(type(x) is not int or x <= 0 for x in (*gaps.values(), *reasons.values()))
        or warmup > proof["symbols"] * WINDOW
        or n - warmup > proof["symbols"] * max(0, SAMPLE - 1 - WINDOW)
        or sum(reasons.values()) > warmup + missing
        or missing > (WINDOW + 1) * sum(reasons.values())
        or proof["evaluated"] + sum(gaps.values()) != n
        or both > min(a, b)
        or not a + b - both <= proof["negative"] <= proof["evaluated"]
    ):
        raise ValueError("inconsistent impact coverage")


class _Impact(Signals):
    def __init__(self, name):
        super().__init__("exit_daily")
        self.name = name
        self.control = name == CONTROL
        self._opened = {}
        self._seen = set()

    def opened(self, book, market, buys, sells, first):
        super().opened(book, market, buys, sells, first)
        for s in sells:
            del self._opened[s]
        for s in buys:
            if s in self._opened or book.holdings[s] != buys[s]:
                raise ValueError("impact requires a new full entry")
            self._opened[s] = market.day
            book.audit["impact_reentries"] += s in self._seen
            self._seen.add(s)

    def decide(self, book, market, menu, equity):
        item = menu.impact
        day = market.day
        if (
            item.day != day
            or day != menu.day
            or day != book.days[-1]
            or book.setup.name != self.name
            or self._opened.keys() != book.holdings.keys()
            or (len(book.days) > WINDOW and item.start != book.days[-WINDOW - 1])
        ):
            raise ValueError("impact session or inventory mismatch")
        for s in sorted(book.holdings):
            if s in self.live:
                continue
            point, _, review = item.rows[s]
            if point is not None:
                event = market.inputs.events.get(day, {}).get(s)
                if (
                    book.prices[s] * 100 != point.close_fen
                    or (s, day) in market.inputs.suspended_days
                    or (s, day) in market.inputs.marks
                    or (event is not None and (event.kind != "cash_dividend" or event.extra_shares))
                    or (event.cash_per_share if event else 0) != point.cash_per_share
                ):
                    raise ValueError("impact terms disagree with settlement")
            if len(book.days) <= WINDOW or self._opened[s] > item.start:
                book.audit["impact_warmup"] += 1
                continue
            if isinstance(review, Gap):
                book.audit["impact_missing"] += 1
                continue
            book.audit["impact_evaluated"] += 1
            if review.exit(control=self.control):
                self._start(
                    book,
                    day,
                    s,
                    "move" if self.control else "impact",
                    dict(
                        opened=self._opened[s],
                        first=item.start,
                        gross=review.gross,
                        blocks=[b._asdict() for b in review.blocks],
                    ),
                    (len(book.days) - 1 - book.setup.offset) % book.setup.interval == 0,
                )
        return super().decide(book, market, menu, equity)


def policy(name):
    if name not in ARMS:
        raise ValueError("unknown impact policy")
    return _Impact(name)
