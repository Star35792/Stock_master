"""Frozen CSI 300 market controls for retrospective, research-only comparisons.

This reader never consults the supplier, raw receipts or the strategy account.
"""

import json
from datetime import date
from decimal import Decimal, localcontext
from hashlib import sha256

from sqlalchemy.orm import Session

from app.repositories.market import index_history as repo

FIRST = date(2017, 11, 20)
LAST = date(2026, 12, 25)
SESSIONS = 2210
DATASET = "csi300_total_return_history_v1"
CODE = "H00300"
SOURCE = "csindex"
PRICE = "000300.SH"
PRICE_HASH = "7311c4994c0179b47600431c5b63cdebb731fd39689ce463eedcb95e9180c030"
PRICE_OBSERVATIONS = "ed468a2164046db53b7476e5982b084849968b6a23221518534af9c53b3bfd81"
LEVEL_HASH = "314b9e211c8da154b4673993a0015025980cf5b7cb596478f633c68ef581a780"
HISTORY_HASH = "996cb66d05d67581e8194a4f990821ec89426bd6f6682c556f2d4b282158b7de"
FLAGS = dict(kind="gross_total_return_close", research_only=True, pit_verified=False)
LINEAGE = ("batch_id", "snapshot_id", "raw_sha256", "observed_at_utc", "row_index")


def canonical(value) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def _invalid(value):
    raise ValueError("nonfinite JSON number")


def decode(value: str):
    return json.loads(
        value, parse_float=Decimal, parse_constant=_invalid, object_pairs_hook=_unique,
    )


def positive(value: str) -> Decimal:
    n = Decimal(value)
    with localcontext(prec=38):
        if not n.is_finite() or not 0 < n < 10**20 or n != n.quantize(Decimal("1e-10")):
            raise ValueError("invalid index close")
    return n


def digest(points: dict[date, Decimal]) -> str:
    items = [(d.isoformat(), format(v, ".10f")) for d, v in points.items()]
    return sha256(canonical(items)).hexdigest()


def price_control(db: Session) -> dict[date, Decimal]:
    days = repo.open_dates(db, "SH", FIRST, LAST)
    if (
        len(days) != SESSIONS or days != sorted(set(days)) or days[0] != FIRST or days[-1] != LAST
        or days != repo.open_dates(db, "SZ", FIRST, LAST)
    ):
        raise ValueError("unexpected trading calendar")
    records = repo.price_history(db, PRICE, FIRST, LAST)
    if [r[0] for r in records] != days or any(
        r[2:6] != ("index", "trusted", False, False)
        or not r[6] or r[6] < 0 or not r[7] for r in records
    ) or len({r[6] for r in records}) != len(days):
        raise ValueError("untrusted or incomplete price control")
    prices = {row[0]: positive(row[1]) for row in records}
    # Match the existing research archive's JSON ordering and separators.
    observations = [(r[0], prices[r[0]], r[7], r[6]) for r in records]
    evidence = sha256(json.dumps(observations, default=str, sort_keys=True).encode()).hexdigest()
    if digest(prices) != PRICE_HASH or evidence != PRICE_OBSERVATIONS:
        raise ValueError("price control changed")
    return prices


def validate(rows, dates: list[date]) -> dict[date, Decimal]:
    if [row[0] for row in rows] != dates or len(set(dates)) != SESSIONS:
        raise ValueError("missing, duplicate or extra total return dates")
    items = []
    result = {}
    for day, source, item, symbol, rank, close, raw_attrs in rows:
        if (source, item, symbol, rank) != (SOURCE, CODE, None, None) or close is None:
            raise ValueError("unexpected total return identity or missing close")
        attrs = decode(raw_attrs)
        if (
            not isinstance(attrs, dict) or set(attrs) != set(FLAGS).union(LINEAGE)
            or attrs["kind"] != FLAGS["kind"] or attrs["pit_verified"] is not False
            or attrs["research_only"] is not True
        ):
            raise ValueError("unexpected research flags or attributes")
        level = result[day] = positive(close)
        items.append([day.isoformat(), format(level, ".10f"), *(attrs[k] for k in LINEAGE)])
    if digest(result) != LEVEL_HASH or sha256(canonical(items)).hexdigest() != HISTORY_HASH:
        raise ValueError("total return level or daily provenance changed")
    return result


def verified_history(db: Session) -> tuple[dict[date, Decimal], dict[date, Decimal]]:
    prices = price_control(db)
    totals = validate(repo.dataset_history(db, DATASET), list(prices))
    return prices, totals
