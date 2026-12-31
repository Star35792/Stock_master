"""Bounded Eastmoney A-share statement pages, kept separate from main-board FY data."""

import json
import re
from datetime import date, datetime
from decimal import Decimal

from app.data_sources import eastmoney_annual as annual, eastmoney_statements as tables
from app.data_sources.eastmoney import EastmoneyDataSource

# FY 2016–19 main-board pages already exist in main_board_annual_statements_crosscheck_v1.
# Fetch only the other two listed SH/SZ boards for those annual periods.
SCOPE = {
    "all": None,
    "growth": ("300000", "399999"),
    "star": ("688000", "689999"),
}
PERIODS = (
    ("2015-12-31", "all"),
    *((f"{year}-{end}", "all") for year in range(2016, 2020)
      for end in ("03-31", "06-30", "09-30")),
    *((f"{year}-12-31", "growth") for year in range(2016, 2020)),
    ("2019-12-31", "star"),
    ("2026-09-30", "all"),
)
TYPES = {"03-31": "003", "06-30": "002", "09-30": "004", "12-31": "001"}


def params(report, period, scope, page):
    if (period, scope) not in PERIODS or report not in tables.REPORTS:
        raise ValueError("unsupported historical statement request")
    if type(page) is not int or not 1 <= page <= 12:
        raise ValueError("invalid page")
    filters = f"""(SECURITY_TYPE_CODE="{annual._A_SHARE}")(REPORT_DATE='{period}')"""
    if bounds := SCOPE[scope]:
        filters += f'(SECURITY_CODE>="{bounds[0]}")(SECURITY_CODE<="{bounds[1]}")'
    return dict(
        reportName=f"RPT_DMSK_FN_{report}", columns=",".join(tables.COLUMNS[report]),
        source="WEB", client="WEB", filter=filters, pageNumber=page,
        pageSize=tables.PAGE_SIZE, sortColumns="SECURITY_CODE,SECUCODE", sortTypes="1,1",
    )


def fetch(report, period, scope, page):
    _, raw = EastmoneyDataSource()._get_json_with_raw(
        tables.HOST, tables.PATH, params(report, period, scope, page), max_bytes=2_000_000,
    )
    return raw


def parse(raw, report, period, scope, page):
    size = params(report, period, scope, page)["pageSize"]
    obj = json.loads(
        raw, parse_float=Decimal, parse_constant=annual._invalid_constant,
        object_pairs_hook=annual._unique,
    )
    if (
        not isinstance(obj, dict) or obj.get("success") is not True
        or type(obj.get("code")) is not int or obj["code"] != 0
        or not isinstance(obj.get("result"), dict)
    ):
        raise ValueError("invalid statement response")
    result = obj["result"]
    count, pages, rows = (result.get(k) for k in ("count", "pages", "data"))
    if (
        type(count) is not int or not 0 < count <= 6000 or type(pages) is not int
        or pages != (count + size - 1) // size or page > pages
        or not isinstance(rows, list) or len(rows) != min(size, count - (page - 1) * size)
    ):
        raise ValueError("incomplete statement page")
    last = ""
    for row in rows:
        if not isinstance(row, dict) or not row.keys() >= set(tables.COLUMNS[report]):
            raise ValueError("missing statement fields")
        code, symbol = row["SECURITY_CODE"], row["SECUCODE"]
        bounds = SCOPE[scope]
        if (
            not isinstance(code, str) or not re.fullmatch("[0-9]{6}", code)
            or symbol not in (f"{code}.SH", f"{code}.SZ", f"{code}.BJ")
            or (bounds and not bounds[0] <= code <= bounds[1])
            or (scope == "growth" and not symbol.endswith(".SZ"))
            or (scope == "star" and not symbol.endswith(".SH"))
            or row["SECURITY_TYPE_CODE"] != annual._A_SHARE or symbol <= last
        ):
            raise ValueError("unexpected security or duplicate key")
        notice = row["NOTICE_DATE"]
        if (
            row["REPORT_DATE"] not in {period, period + " 00:00:00"}
            or row["DATE_TYPE_CODE"] != TYPES[period[5:]] or row["REPORT_TYPE_CODE"] != "001"
            or not isinstance(notice, str) or not annual._TIME.fullmatch(notice)
            or datetime.fromisoformat(notice).date() < date.fromisoformat(period)
        ):
            raise ValueError("invalid reporting period or notice")
        for name in tables.NUMERIC[report]:
            row[name] = annual._amount(row[name])
        last = symbol
    return count, rows


def complete(parts):
    """Reject drift and cross-page duplicates before counting a period as complete."""
    total = parts[0][0]
    symbols = [r["SECUCODE"] for _, rows in parts for r in rows]
    if (
        any(n != total for n, _ in parts) or len(symbols) != total
        or symbols != sorted(set(symbols))
    ):
        raise ValueError("inconsistent statement pages")
    return set(symbols)
