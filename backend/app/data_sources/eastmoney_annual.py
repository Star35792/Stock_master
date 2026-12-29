"""Dated Eastmoney annual-report observations for reconciliation, never a PIT universe.

Return the provider's text unchanged for raw capture. Keep the three provider
timestamps distinct from the report period and from the caller's capture time.
Market labels can reflect today's issuer status even on old reports. Industry,
names and other current attributes are deliberately excluded from the projection.
"""

import json
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from itertools import pairwise
from typing import Never

from app.data_sources import eastmoney

REPORT = "RPT_LICO_FN_CPD"
HOST = eastmoney.VALUATION_HISTORY_HOST
PATH = "/api/data/v1/get"
PAGE_SIZE = 500
_MAX_ROWS = 10000
_A_SHARE = "058001001"
_TIMES = ("NOTICE_DATE", "EITIME", "UPDATE_DATE")
NUMERIC = (
    "BASIC_EPS", "DEDUCT_BASIC_EPS", "TOTAL_OPERATE_INCOME", "PARENT_NETPROFIT",
    "WEIGHTAVG_ROE", "BPS", "MGJYXJJE",
)
COLUMNS = (
    "SECUCODE", "SECURITY_CODE", "SECURITY_TYPE_CODE", "ORG_CODE", "REPORTDATE",
    *_TIMES, *NUMERIC,
)
_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?: [0-9]{2}:[0-9]{2}:[0-9]{2})?")
_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")


def _check_request(year: int, page: int) -> None:
    if type(year) is not int or not 2016 <= year <= 2025:
        raise ValueError("annual reconciliation requires a fiscal year from 2016 to 2025")
    if type(page) is not int or not 1 <= page <= (_MAX_ROWS+PAGE_SIZE-1)//PAGE_SIZE:
        raise ValueError("invalid annual report page number")


def request_params(year: int, page: int) -> dict[str, object]:
    """Reconstruct the exact request, including the supplier's distinct quote syntaxes."""
    _check_request(year, page)
    return {
        "reportName": REPORT,
        "columns": ",".join(COLUMNS),
        "source": "WEB",
        "client": "WEB",
        "filter": (
            f'(SECURITY_TYPE_CODE="{_A_SHARE}")'
            f"(REPORTDATE='{year}-12-31')"
            '(TRADE_MARKET_CODE!="069001017")'
        ),
        "pageNumber": page,
        "pageSize": PAGE_SIZE,
        "sortColumns": "SECURITY_CODE,SECUCODE",
        "sortTypes": "1,1",
    }


def fetch(year: int, page: int) -> str:
    """Fetch one unmodified UTF-8 body using the shared timeout and retry policy."""
    params = request_params(year, page)
    _, raw = eastmoney.EastmoneyDataSource()._get_json_with_raw(
        HOST, PATH, params, max_bytes=2_000_000,
    )
    return raw


def _unique(items: list[tuple]) -> dict:
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError("duplicate JSON key in annual evidence")
    return obj


def _invalid_constant(value: str) -> Never:
    raise ValueError(f"invalid annual JSON number: {value}")


def _amount(value: object) -> Decimal | None:
    if value is None:
        return None
    if type(value) not in (int, Decimal) and not (
        isinstance(value, str) and _NUMBER.fullmatch(value)
    ):
        raise ValueError("invalid annual financial value")
    number = Decimal(value)
    if not number.is_finite():
        raise ValueError("non-finite annual financial value")
    return number


def _row(item: object, year: int) -> dict:
    if not isinstance(item, dict) or not item.keys() >= set(COLUMNS):
        raise ValueError("missing annual financial column")
    row = {k: item[k] for k in COLUMNS}
    code = row["SECURITY_CODE"]
    if (
        row["SECURITY_TYPE_CODE"] != _A_SHARE
        or not isinstance(code, str) or not re.fullmatch(r"(?:00|30|60|68)[0-9]{4}", code)
        or row["SECUCODE"] != eastmoney.normalize_symbol(code)
        or not isinstance(row["ORG_CODE"], str) or not re.fullmatch("[0-9]+", row["ORG_CODE"])
    ):
        raise ValueError("unexpected security or issuer on the Shanghai/Shenzhen annual page")
    period = f"{year}-12-31"
    if row["REPORTDATE"] not in (period, period+" 00:00:00"):
        raise ValueError("wrong annual reporting period")
    for field in _TIMES:
        stamp = row[field]
        if not isinstance(stamp, str) or not _TIME.fullmatch(stamp):
            raise ValueError(f"missing or malformed annual {field}")
        if datetime.fromisoformat(stamp).date().isoformat() < period:
            raise ValueError(f"annual {field} precedes the reporting period")
    for field in NUMERIC:
        row[field] = _amount(row[field])
    return row


def parse(raw: str, year: int, page: int) -> tuple[int, int, tuple[dict, ...]]:
    """Check one page. Numeric values stay in supplier units, including ROE in percent."""
    _check_request(year, page)
    if not isinstance(raw, str):
        raise ValueError("expected raw annual report text")
    try:
        response = json.loads(
            raw, parse_float=Decimal, parse_constant=_invalid_constant, object_pairs_hook=_unique,
        )
        if (
            not isinstance(response, dict) or response.get("success") is not True
            or type(response.get("code", 0)) is not int or response.get("code", 0) != 0
            or not isinstance(response.get("result"), dict)
        ):
            raise ValueError("supplier rejected the annual report request")
        result = response["result"]
        pages, count, data = result.get("pages"), result.get("count"), result.get("data")
        if (
            type(count) is not int or not 1 <= count <= _MAX_ROWS
            or type(pages) is not int or pages != (count+PAGE_SIZE-1)//PAGE_SIZE
            or page > pages or not isinstance(data, list)
            or len(data) != min(PAGE_SIZE, count-(page-1)*PAGE_SIZE)
        ):
            raise ValueError("incomplete annual report pagination")
        rows = tuple(_row(item, year) for item in data)
    except InvalidOperation as exc:
        raise ValueError("invalid annual report decimal") from exc
    if any(a["SECUCODE"] >= b["SECUCODE"] for a, b in pairwise(rows)):
        raise ValueError("duplicate or out-of-order annual report key")
    return pages, count, rows


def parse_year(raw_pages: list[str], year: int) -> tuple[dict, ...]:
    """Reject missing, duplicated or reordered pages before returning any annual rows."""
    if not isinstance(raw_pages, list) or not raw_pages:
        raise ValueError("no annual report pages supplied")
    pages, count, rows = parse(raw_pages[0], year, 1)
    if len(raw_pages) != pages:
        raise ValueError("missing or extra annual report pages")
    result = list(rows)
    for page, raw in enumerate(raw_pages[1:], 2):
        n, total, rows = parse(raw, year, page)
        if (n, total) != (pages, count) or result[-1]["SECUCODE"] >= rows[0]["SECUCODE"]:
            raise ValueError("annual count changed or page boundaries overlap")
        result.extend(rows)
    if len(result) != count:
        raise ValueError("incomplete annual report year")
    return tuple(result)
