"""Frozen H00922 market reader. Neither raw evidence nor network data enter comparisons."""

from datetime import date
from decimal import Decimal
from hashlib import sha256

from sqlalchemy.orm import Session

from app.repositories.market import index_history as repo
from app.services.csi300_history import FLAGS, LINEAGE, SOURCE, canonical, decode, digest, positive

DATASET = "csi_dividend_total_return_history_v1"
CODE, PRICE = "H00922", "000922"
FIRST, LAST, SESSIONS = date(2021, 1, 18), date(2026, 12, 25), 1440
LEVEL_HASH = "c7ab05073813c61e46af5352994fef3a81675d76e90e3949e01a4b97b561ab81"
PRICE_HASH = "6c9b88a33f291c547c0e2ce3612e2456496a31dfc2d5fead764f65a1f0cd59cd"


def calendar(db: Session) -> list[date]:
    days = repo.open_dates(db, "SH", FIRST, LAST)
    if (
        len(days) != SESSIONS
        or days != sorted(set(days))
        or days[0] != FIRST
        or days[-1] != LAST
        or days != repo.open_dates(db, "SZ", FIRST, LAST)
    ):
        raise ValueError("unexpected CSI dividend calendar")
    return days


def validate(rows, days: list[date]):
    """Compute the receipt-dependent seal before publication and on every market read."""
    if [r[0] for r in rows] != days or len(set(days)) != SESSIONS:
        raise ValueError("missing, duplicate or extra CSI dividend dates")
    prices, levels, items = {}, {}, []
    for day, source, code, symbol, rank, close, attrs in rows:
        meta = decode(attrs)
        if (
            (source, code, symbol, rank) != (SOURCE, CODE, None, None)
            or close is None
            or not isinstance(meta, dict)
            or set(meta) != set(FLAGS).union(LINEAGE, {"price"})
            or meta["kind"] != FLAGS["kind"]
            or meta["research_only"] is not True
            or meta["pit_verified"] is not False
            or not isinstance(meta["price"], dict)
            or set(meta["price"]) != set(LINEAGE).union({"code", "close"})
            or meta["price"]["code"] != PRICE
            or type(meta["price"]["close"]) is not str
        ):
            raise ValueError("invalid CSI dividend identity, flags or control")
        prices[day] = positive(meta["price"]["close"])
        levels[day] = positive(close)
        items.append([day.isoformat(), format(levels[day], ".10f"), meta])
    if digest(levels) != LEVEL_HASH or digest(prices) != PRICE_HASH:
        raise ValueError("CSI dividend levels changed")
    return prices, levels, sha256(canonical(items)).hexdigest()


def verified_history(
    db: Session, *, provenance_sha256: str
) -> tuple[dict[date, Decimal], dict[date, Decimal]]:
    """Require the independent seal fixed by the caller after the capture audit."""
    prices, levels, seal = validate(repo.dataset_history(db, DATASET), calendar(db))
    if seal != provenance_sha256:
        raise ValueError("CSI dividend provenance changed")
    return prices, levels
