"""Rank one frozen close. Execution, cash and next-session information stay outside."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction

from app.market.stock_board import StockBoard, stock_board

VERSION = "mixed_candidate_queue_v1"
NAMES = (
    "old", "low", "stable", "yield", "strength", "sector", "fund",
    "blend", "immediate", "scaled", "no_chip",
)
STOCKS = NAMES[:6]
SOURCES = ("low", "sector", "fund")
KEEP = 16
ONE = Decimal(1)
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


@dataclass(frozen=True, slots=True)
class Pick:
    symbol: str
    industry: str
    z: Decimal | None
    source: str
    score: Fraction | None = None


def _label(value):
    if not isinstance(value, str) or not value or value.strip() != value:
        raise ValueError("missing or noncanonical industry")
    return value


def _number(value):
    if isinstance(value, str) and _NUMBER.fullmatch(value):
        try:
            value = Decimal(value)
        except InvalidOperation as exc:
            raise ValueError("invalid strength") from exc
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError("expected finite decimal strength")
    return value


def _stocks(rows, ranks):
    """Validate the compact stock table without changing the order in any arm."""
    if (
        not isinstance(rows, (list, tuple)) or not isinstance(ranks, Mapping)
        or set(ranks) != set(STOCKS)
    ):
        raise ValueError("invalid frozen stock groups")
    seen, table = set(), []
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) != 4:
            raise ValueError("invalid stock observation")
        symbol, industry, trend, value = row
        if (
            not isinstance(symbol, str) or symbol != symbol.upper() or symbol in seen
            or stock_board(symbol) not in (StockBoard.SH_MAIN, StockBoard.SZ_MAIN)
            or (trend is not None and (type(trend) is not int or trend not in (0, 1)))
        ):
            raise ValueError("invalid stock identity or momentum flag")
        seen.add(symbol)
        z = None if value is None else _number(value)
        # Rounded zero may come from either direction. Missing volatility can leave z unknown.
        if z is not None and (
            trend is None or (trend == 0 and z > 0) or (trend == 1 and z < 0)
        ):
            raise ValueError("inconsistent stock momentum and strength")
        table.append((symbol, _label(industry), trend, z))
    used, groups = set(), {}
    for name in STOCKS:
        ids = ranks[name]
        if (
            not isinstance(ids, (list, tuple)) or len(ids) > (16 if name == "old" else 24)
            or any(type(i) is not int or not 0 <= i < len(table) for i in ids)
            or len(set(ids)) != len(ids)
        ):
            raise ValueError("invalid or duplicate stock rank")
        used.update(ids)
        ordered = (table[i] for i in ids)
        groups[name] = tuple(
            Pick(symbol, industry, z, name) for symbol, industry, trend, z in ordered if trend == 1
        )
    if len(used) != len(table):
        raise ValueError("stock row missing from every shortlist")
    return groups


def _funds(funds):
    if not isinstance(funds, Mapping):
        raise ValueError("expected a daily ETF panel")
    picks = []
    for symbol, item in funds.items():
        if (
            not isinstance(symbol, str) or not re.fullmatch(r"5[0-9]{5}\.SH", symbol)
            or getattr(item, "symbol", None) != symbol
        ):
            raise ValueError("invalid ETF identity")
        industry = _label(getattr(item, "industry", None))
        momentum = getattr(item, "momentum", None)
        z = getattr(item, "z", None)
        if (
            not all(isinstance(v, Decimal) and v.is_finite() for v in (momentum, z))
            or (z > 0 and momentum <= 0) or (z < 0 and momentum >= 0)
        ):
            raise ValueError("inconsistent ETF momentum and strength")
        if momentum > 0:
            picks.append(Pick(symbol, industry, z, "fund"))
    # Decimal unary minus applies the current context; copy_negate preserves every digit.
    return tuple(sorted(picks, key=lambda p: (p.z.copy_negate(), p.symbol)))


def blend(groups, *, no_chip=False, sources=SOURCES):
    best = {}
    for name in sources:
        eligible = (
            p for p in groups[name] if p.z is not None and p.z > 0
            and not (no_chip and p.industry == "半导体")
        )
        for rank, pick in enumerate(eligible, start=1):
            z = Fraction(pick.z)
            score = z / (1 + z) * Fraction(8, 7 + rank)
            prior = best.get(pick.symbol)
            # On an exact tie for the same security, keep the first source in SOURCES.
            if prior is None or score > prior.score:
                best[pick.symbol] = Pick(pick.symbol, pick.industry, pick.z, name, score)
    return tuple(sorted(best.values(), key=lambda p: (-p.score, p.symbol)))


def queues(rows, ranks, funds) -> dict[str, tuple[Pick, ...]]:
    """The three execution variants share one immutable mixed ranking."""
    groups = _stocks(rows, ranks)
    groups["fund"] = _funds(funds)
    mixed = blend(groups)
    groups.update(blend=mixed, immediate=mixed, scaled=mixed, no_chip=blend(groups, no_chip=True))
    return groups


def prioritize(name, queue, holdings: dict) -> tuple[Pick, ...]:
    """Retained names move to the front stably. Never discard a later affordable candidate."""
    if (
        name not in NAMES or not isinstance(holdings, Mapping)
        or any(type(q) is not int or q < 0 for q in holdings.values())
        or not isinstance(queue, (list, tuple)) or any(not isinstance(p, Pick) for p in queue)
        or len({p.symbol for p in queue}) != len(queue)
    ):
        raise ValueError("invalid queue, variant or actual holdings")
    ordered = tuple(queue)
    if name == "immediate" or not holdings:
        return ordered
    head = sorted(ordered[:KEEP], key=lambda p: not holdings.get(p.symbol, 0))
    return tuple(head) + ordered[KEEP:]


def scale(name, pick) -> Decimal:
    """Scale the requested seat, never the entire portfolio or the ranking score."""
    if name not in NAMES or not isinstance(pick, Pick):
        raise ValueError("invalid sizing variant or pick")
    if name != "scaled":
        return ONE
    if not isinstance(pick.z, Decimal) or not pick.z.is_finite() or pick.z <= 0:
        raise ValueError("scaled seat needs positive strength")
    return min(ONE, pick.z)
