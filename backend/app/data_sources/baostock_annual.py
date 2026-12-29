"""Validate BaoStock 0.9.4 fourth-quarter financial responses, without any SDK or I/O.

The wire schema has no currency or revision clock. CNY is an assumption for
main-board A-share amounts. pubDate does not establish historical availability.
"""

import json
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, DecimalException

from app.market.stock_board import StockBoard, stock_board

VERSION = "baostock_annual_v1"
SDK_VERSION = "0.9.4"
_ID = ("code", "pubDate", "statDate")
FIELDS = {
    "profit": (
        *_ID, "roeAvg", "npMargin", "gpMargin", "netProfit", "epsTTM", "MBRevenue",
        "totalShare", "liqaShare",
    ),
    "cash": (
        *_ID, "CAToAsset", "NCAToAsset", "tangibleAssetToAsset", "ebitToInterest",
        "CFOToOR", "CFOToNP", "CFOToGr",
    ),
    "balance": (
        *_ID, "currentRatio", "quickRatio", "cashRatio", "YOYLiability", "liabilityToAsset",
        "assetToEquity",
    ),
}
KINDS = tuple(FIELDS)
MAX_BYTES = 4096
_NUM = re.compile(r"[+-]?[0-9]+(?:\.[0-9]+)?(?:[Ee][+-]?[0-9]+)?")


@dataclass(frozen=True, slots=True)
class Annual:
    symbol: str
    year: int
    kind: str
    pub_date: date
    stat_date: date
    amounts: tuple[Decimal | None, ...]

    @property
    def values(self) -> dict[str, Decimal | None]:
        """Keep vendor names, including epsTTM and MBRevenue, with their original semantics."""
        return dict(zip(FIELDS[self.kind][3:], self.amounts, strict=True))


def code(symbol: str) -> str:
    if (
        not isinstance(symbol, str) or not re.fullmatch(r"[0-9]{6}\.(SH|SZ)", symbol)
        or stock_board(symbol) not in (StockBoard.SH_MAIN, StockBoard.SZ_MAIN)
    ):
        raise ValueError("invalid BaoStock main-board symbol")
    return symbol[-2:].lower()+"."+symbol[:6]


def _request(symbol, year, kind):
    if type(year) is not int or not 2016 <= year <= 2025 or kind not in KINDS:
        raise ValueError("invalid BaoStock annual period or table")
    return code(symbol)


def _unique(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate BaoStock envelope key")
    return value


def _number(value):
    if value == "":
        return None
    if not _NUM.fullmatch(value):
        raise ValueError("invalid BaoStock decimal")
    try:
        amount = Decimal(value)
    except DecimalException as exc:
        raise ValueError("invalid BaoStock decimal") from exc
    if (
        not amount.is_finite() or not -18 <= amount.as_tuple().exponent < 26
        or amount.adjusted() >= 26
    ):
        raise ValueError("out-of-range BaoStock decimal")
    return amount


def _data(obj, kind):
    if (
        not isinstance(obj, dict) or obj.keys() != {"fields", "data"}
        or obj["fields"] != list(FIELDS[kind])
        or not isinstance(obj["data"], list) or len(obj["data"]) > 1
        or any(
            not isinstance(row, list) or len(row) != len(FIELDS[kind])
            or any(not isinstance(cell, str) for cell in row)
            for row in obj["data"]
        )
    ):
        raise ValueError("invalid BaoStock annual field order, row count or type")
    return obj["data"]


def capture(result, symbol: str, year: int, kind: str) -> str:
    """Serialize the original screen, without advancing an SDK cursor or converting numbers."""
    _request(symbol, year, kind)
    if getattr(result, "error_code", None) != "0":
        raise ValueError("BaoStock annual query failed")
    if getattr(result, "currency", None) not in (None, "CNY"):
        raise ValueError("unexpected BaoStock currency")
    obj = dict(fields=getattr(result, "fields", None), data=getattr(result, "data", None))
    _data(obj, kind)
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if len(raw.encode()) > MAX_BYTES:
        raise ValueError("oversized BaoStock annual response")
    return raw


def parse(raw: str, symbol: str, year: int, kind: str) -> Annual | None:
    """Validate the archived JSON and preserve empty numeric cells as unknown."""
    expected = _request(symbol, year, kind)
    if not isinstance(raw, str) or len(raw.encode()) > MAX_BYTES:
        raise ValueError("invalid BaoStock annual raw text")
    try:
        rows = _data(json.loads(raw, object_pairs_hook=_unique), kind)
    except RecursionError as exc:
        raise ValueError("invalid BaoStock envelope depth") from exc
    if not rows:
        return None
    (row,) = rows
    symbol_code, announced, period = row[:3]
    end = date(year, 12, 31)
    if symbol_code != expected or period != end.isoformat():
        raise ValueError("wrong BaoStock issuer or fiscal year")
    day = date.fromisoformat(announced)
    if day.isoformat() != announced or day <= end:
        raise ValueError("invalid BaoStock publication date")
    return Annual(symbol, year, kind, day, end, tuple(map(_number, row[3:])))
