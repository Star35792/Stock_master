"""Bind the demand rule to the frozen income queue and the read-only market snapshot."""

from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from types import MappingProxyType, SimpleNamespace
from typing import NamedTuple

import duckdb

from app.strategies.income_demand import WINDOW, DailyTrade, demand_score, entry_symbols
from scripts.ingest.price_volume_bounds import feasible_prints
from scripts.research import lake_market, main_board_eligibility as scope
from scripts.research.freeze_main_board import CATALOG
from scripts.research.pure_stock_signals import Signals
from scripts.research.replay_dynamic_stock_pool import digest

NAME = "income_demand"
MATCHED = "income_demand_count"
VERSION = "income_demand_v1"
SNAPSHOT = 131


class Signal(NamedTuple):
    day: date
    symbols: tuple[str, ...]
    scores: tuple[int | None, ...]
    gaps: tuple[str | None, ...]
    input_sha256: str


def _whole(value, scale):
    if not isinstance(value, Decimal) or not value.is_finite():
        return None
    n, d = value.as_integer_ratio()
    result, remainder = divmod(n * scale, d)
    return None if remainder else result


def _observation(row, catalog):
    s, day, states, kind, quality, suspect, suspended, source, _, *terms = row
    listing = catalog.master.get(s)
    if not listing or not listing.valid(day):
        return None, "outside_listing"
    if not states or any(
        not (src or "").strip() or type(batch) is not int or batch <= 0 for _, src, batch in states
    ):
        return None, "missing_status"
    groups = {state for state, *_ in states}
    if len(groups) != 1 or not groups <= {"normal", "st", "star_st"}:
        return None, "blocked_status"
    if kind is None:
        return None, "missing_bar"
    if (
        kind != "stock"
        or quality != "trusted"
        or suspect is not False
        or suspended is not False
        or not (source or "").strip()
    ):
        return None, "untrusted_bar"
    units = [_whole(v, scale) for v, scale in zip(terms, (100, 100, 100, 100, 1, 100), strict=True)]
    if not feasible_prints(*units):
        return None, "infeasible_trades"
    return DailyTrade(*units[3:]), None


def _inputs(con, days, keys):
    scope.verify_days(con, days)
    catalog = scope.catalog(con)
    if catalog.sha256 != CATALOG:
        raise ValueError("changed demand security catalog")
    rows, errors, evidence = defaultdict(dict), {}, {}
    if not keys:
        return rows, errors, evidence
    symbols, dates = zip(*keys, strict=True)
    cursor = con.execute(
        """
        WITH wanted AS (SELECT unnest(?) AS symbol, unnest(?) AS trade_date),
        statuses AS (
            SELECT symbol, trade_date,
                   list((status,source_name,batch_id) ORDER BY status,source_name,batch_id) states
            FROM control.market.security_status_event JOIN wanted USING(symbol,trade_date)
            WHERE trade_date BETWEEN ? AND ? GROUP BY symbol,trade_date
        )
        SELECT w.symbol,w.trade_date,s.states,b.security_type,b.quality_status,b.is_suspect,
               b.is_suspended,b.source_name,b.selected_raw_id,b.open,b.high,b.low,b.close,
               b.volume,b.amount
        FROM wanted w LEFT JOIN statuses s USING(symbol,trade_date)
        LEFT JOIN market.daily_bar b ON b.symbol=w.symbol AND b.trade_date=w.trade_date
             AND b.adjust_type='none' AND b.trade_date BETWEEN ? AND ?
        ORDER BY w.symbol,w.trade_date
    """,
        [list(symbols), list(dates), days[0], days[-1], days[0], days[-1]],
    )
    seen = set()
    stream = (r for batch in iter(lambda: cursor.fetchmany(4096), []) for r in batch)
    for key, row in zip(keys, stream, strict=True):
        if row[:2] != key:
            raise ValueError("duplicate or misaligned demand quote")
        raw_id = row[8]
        if raw_id is not None:
            if type(raw_id) is not int or raw_id <= 0 or raw_id in seen:
                raise ValueError("invalid or reused demand source identity")
            seen.add(raw_id)
        evidence[key] = digest(row)
        value, reason = _observation(row, catalog)
        if reason:
            errors[key] = reason
        else:
            rows[key[0]][key[1]] = value
    return rows, errors, evidence


def _symbols(menu):
    return tuple(p.symbol for p in menu.close["income"])


def _summary(daily, menus):
    if not daily or list(daily) != list(menus) or list(daily) != sorted(daily):
        raise ValueError("misaligned demand calendar")
    reasons = Counter()
    positive = negative = zero = changed = 0
    for day, item in daily.items():
        if (
            item.day != day
            or menus[day].day != day
            or getattr(menus[day], "demand", item) != item
            or item.symbols != _symbols(menus[day])
            or len(item.scores) != len(item.gaps)
            or any((k is None) != bool(gap) for k, gap in zip(item.scores, item.gaps, strict=True))
        ):
            raise ValueError("misaligned demand signal")
        selected = entry_symbols(item.symbols, item.scores)
        changed += selected != entry_symbols(item.symbols, item.scores, matched=True)
        positive += len(selected)
        zero += item.scores.count(0)
        negative += sum(k < 0 for k in item.scores if k is not None)
        reasons.update(gap for gap in item.gaps if gap)
    observed = positive + zero + negative
    return dict(
        version=VERSION,
        research_only=True,
        automatic_promotion=False,
        pit_verified=False,
        snapshot=SNAPSHOT,
        release=lake_market.src.TAG,
        window=WINDOW,
        sessions=len(daily),
        candidates=observed + reasons.total(),
        observed=observed,
        positive=positive,
        zero=zero,
        negative=negative,
        missing=reasons.total(),
        reasons=dict(reasons),
        changed_days=changed,
        input_sha256=digest([(d, item.input_sha256) for d, item in daily.items()]),
        signal_sha256=digest([item[:-1] for item in daily.values()]),
    )


def verify(daily, proof, menus):
    """Recompute all signal, coverage and ordered source fingerprints against the receipt."""
    if _summary(daily, menus) != proof:
        raise ValueError("demand observations differ from the frozen receipt")


def prepare(history, menus):
    """Read each requested symbol/date once. Later appearances only affect query batching."""
    if lake_market._active.get() != SNAPSHOT:
        raise ValueError("requires the pinned demand snapshot")
    days = list(history.days[-(len(menus) + WINDOW - 1) :])
    if not menus or list(menus) != days[WINDOW - 1 :]:
        raise ValueError("missing demand prehistory or changed candidate dates")
    windows = {d: days[i : i + WINDOW] for i, d in enumerate(menus)}
    keys = sorted({(s, t) for d, w in windows.items() for s in _symbols(menus[d]) for t in w})
    with duckdb.connect(
        config={
            "threads": 2,
            "memory_limit": "2GB",
            "max_temp_directory_size": "0B",
        }
    ) as con:
        if not lake_market.install(con, lake_market.src.TAG):
            raise ValueError("missing demand snapshot views")
        rows, errors, evidence = _inputs(con, days, keys)
    daily = {}
    for day, window in windows.items():
        names = _symbols(menus[day])
        scores = tuple(demand_score(window, rows[s]) for s in names)
        # Count only the first missing observation in each candidate's window.
        gaps = tuple(next((errors[s, d] for d in window if (s, d) in errors), None) for s in names)
        source = digest((CATALOG, window, [evidence[s, d] for s in names for d in window]))
        daily[day] = Signal(day, names, scores, gaps, source)
    return MappingProxyType(daily), _summary(daily, menus)


class _Demand(Signals):
    def __init__(self, name):
        super().__init__("exit_daily")
        self.matched = name == MATCHED

    def decide(self, book, market, menu, equity):
        if len(book.days) <= book.setup.offset or len(book.holdings) >= self.budget.seats:
            return super().decide(book, market, menu, equity)
        item = menu.demand
        if item.day != menu.day or item.symbols != _symbols(menu):
            raise ValueError("demand signal and entry queue disagree")
        allowed = entry_symbols(item.symbols, item.scores, matched=self.matched)
        queue = tuple(p for p in menu.close["income"] if p.symbol in allowed)
        view = SimpleNamespace(day=menu.day, close={"income": queue})
        return super().decide(book, market, view, equity)


def policy(name: str) -> Signals:
    if name not in (NAME, MATCHED):
        raise ValueError("unknown demand policy")
    return _Demand(name)
