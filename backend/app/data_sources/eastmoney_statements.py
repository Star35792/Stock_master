"""Eastmoney DMSK annual financial observations for cross-source reconciliation.

Each statement has its own NOTICE_DATE, potentially from a later restatement.
These tables supply neither the initial release date nor an edit timestamp.
Keep DATA_STATE opaque and the actual raw capture time separate. The code
ranges limit transport volume and cannot establish historical listing eligibility.
"""

import json
import re
from collections import Counter
from datetime import datetime
from decimal import Context, Decimal, DecimalException, Inexact, localcontext
from hashlib import sha256
from itertools import pairwise

from app.data_sources import eastmoney, eastmoney_annual as annual
from app.market.stock_board import StockBoard, stock_board

VERSION = "eastmoney_annual_statements_v1"
HOST, PATH = annual.HOST, annual.PATH
PAGE_SIZE = 500  # Larger requests are silently capped by the provider.
REPORTS = ("BALANCE", "INCOME", "CASHFLOW")
EXCHANGES = ("SH", "SZ")
_SCOPE = {
    "SH": ("600000", "605999", StockBoard.SH_MAIN),
    "SZ": ("000001", "004999", StockBoard.SZ_MAIN),
}
_IDENTITY = (
    "SECUCODE", "SECURITY_CODE", "ORG_CODE", "SECURITY_TYPE_CODE",
    "DATE_TYPE_CODE", "REPORT_TYPE_CODE", "DATA_STATE", "NOTICE_DATE", "REPORT_DATE",
)
NUMERIC = {
    "BALANCE": ("TOTAL_ASSETS", "TOTAL_LIABILITIES", "TOTAL_EQUITY", "MONETARYFUNDS"),
    "INCOME": (
        "PARENT_NETPROFIT", "DEDUCT_PARENT_NETPROFIT", "TOTAL_OPERATE_INCOME",
        "OPERATE_INCOME", "OPERATE_PROFIT", "TOTAL_PROFIT", "INCOME_TAX",
    ),
    "CASHFLOW": (
        "NETCASH_OPERATE", "NETCASH_INVEST", "NETCASH_FINANCE", "CCE_ADD", "BEGIN_CCE", "END_CCE",
    ),
}
COLUMNS = {key: (*_IDENTITY, *values) for key, values in NUMERIC.items()}
_DIFFERENCES = {
    "BALANCE": {"balance_residual": ("TOTAL_ASSETS", "TOTAL_LIABILITIES", "TOTAL_EQUITY")},
    "INCOME": {"net_profit_derived": ("TOTAL_PROFIT", "INCOME_TAX")},
    "CASHFLOW": {
        "fx_residual": ("CCE_ADD", "NETCASH_OPERATE", "NETCASH_INVEST", "NETCASH_FINANCE"),
        "cash_change_residual": ("END_CCE", "BEGIN_CCE", "CCE_ADD"),
    },
}


def _check(report: str, year: int, exchange: str, page: int) -> None:
    if report not in REPORTS or exchange not in EXCHANGES:
        raise ValueError("unsupported annual statement or exchange")
    if type(year) is not int or not 2016 <= year <= 2025:
        raise ValueError("expected an annual statement from 2016 to 2025")
    if type(page) is not int or not 1 <= page <= (6000+PAGE_SIZE-1)//PAGE_SIZE:
        raise ValueError("invalid annual statement page")


def request_params(report: str, year: int, exchange: str, page: int) -> dict[str, object]:
    """Return the precise, replayable parameters for one exchange and fiscal year."""
    _check(report, year, exchange, page)
    low, high, _ = _SCOPE[exchange]
    return {
        "reportName": f"RPT_DMSK_FN_{report}",
        "columns": ",".join(COLUMNS[report]),
        "source": "WEB",
        "client": "WEB",
        "filter": (
            f'(SECURITY_TYPE_CODE="{annual._A_SHARE}")'
            f'(SECURITY_CODE>="{low}")(SECURITY_CODE<="{high}")'
            f"(REPORT_DATE='{year}-12-31')"
        ),
        "pageNumber": page,
        "pageSize": PAGE_SIZE,
        "sortColumns": "SECURITY_CODE,SECUCODE",
        "sortTypes": "1,1",
    }


def fetch(report: str, year: int, exchange: str, page: int) -> str:
    """The caller archives this exact UTF-8 text before parsing, including unsuccessful replies."""
    params = request_params(report, year, exchange, page)
    _, raw = eastmoney.EastmoneyDataSource()._get_json_with_raw(
        HOST, PATH, params, max_bytes=2_000_000,
    )
    return raw


def _row(item: object, report: str, year: int, exchange: str) -> dict:
    if not isinstance(item, dict) or not item.keys() >= set(COLUMNS[report]):
        raise ValueError("missing annual statement field")
    row = {key: item[key] for key in COLUMNS[report]}
    code, issuer, state = row["SECURITY_CODE"], row["ORG_CODE"], row["DATA_STATE"]
    if (
        not isinstance(code, str) or not re.fullmatch("[0-9]{6}", code)
        or row["SECUCODE"] != f"{code}.{exchange}"
        or stock_board(row["SECUCODE"]) != _SCOPE[exchange][2]
        or row["SECURITY_TYPE_CODE"] != annual._A_SHARE
        or not isinstance(issuer, str) or not re.fullmatch("[0-9]+", issuer)
    ):
        raise ValueError("wrong main-board security or issuer")
    notice, period = row["NOTICE_DATE"], f"{year}-12-31"
    if (
        row["DATE_TYPE_CODE"] != "001" or row["REPORT_TYPE_CODE"] != "001"
        or row["REPORT_DATE"] not in (period, period+" 00:00:00")
        or not isinstance(state, str) or not re.fullmatch("[0-9]+", state)
        or not isinstance(notice, str) or not annual._TIME.fullmatch(notice)
        or datetime.fromisoformat(notice).date().isoformat() < period
    ):
        raise ValueError("wrong statement period, type, state or notice date")
    for field in NUMERIC[report]:
        row[field] = annual._amount(row[field])
    return row


def _page(raw: str, report: str, year: int, exchange: str, page: int, *, decode_row=_row):
    _check(report, year, exchange, page)
    if not isinstance(raw, str):
        raise ValueError("expected annual statement raw text")
    try:
        response = json.loads(
            raw, parse_float=Decimal, parse_constant=annual._invalid_constant,
            object_pairs_hook=annual._unique,
        )
        if (
            not isinstance(response, dict) or response.get("success") is not True
            or type(response.get("code")) is not int or response["code"] != 0
            or not isinstance(response.get("result"), dict)
        ):
            raise ValueError("statement request failed")
        value = response["result"]
        pages, count, data = value.get("pages"), value.get("count"), value.get("data")
        if (
            type(count) is not int or not 1 <= count <= 6000
            or type(pages) is not int or pages != (count+PAGE_SIZE-1)//PAGE_SIZE
            or page > pages or not isinstance(data, list)
            or len(data) != min(PAGE_SIZE, count-(page-1)*PAGE_SIZE)
        ):
            raise ValueError("incomplete statement pagination")
        rows = tuple(decode_row(item, report, year, exchange) for item in data)
    except DecimalException as exc:
        raise ValueError("invalid statement amount") from exc
    if any(a["SECUCODE"] >= b["SECUCODE"] for a, b in pairwise(rows)):
        raise ValueError("duplicate or out-of-order statement")
    # The provider version varies between pages. It is not a revision time.
    version = response.get("version")
    if version is not None and not isinstance(version, str):
        raise ValueError("invalid supplier version")
    return pages, count, rows, version


def parse(
    raw: str, report: str, year: int, exchange: str, page: int,
) -> tuple[int, int, tuple[dict, ...]]:
    """Parse a single page without passing any financial value through a float."""
    pages, count, rows, _ = _page(raw, report, year, exchange, page)
    return pages, count, rows


def _complete(raw_pages: list[str], report: str, year: int, exchange: str):
    if not isinstance(raw_pages, list) or not raw_pages:
        raise ValueError("no annual statement pages")
    rows, versions, count = [], [], None
    for page, raw in enumerate(raw_pages, 1):
        pages, n, part, version = _page(raw, report, year, exchange, page)
        if (
            pages != len(raw_pages) or count is not None and count != n
            or rows and rows[-1]["SECUCODE"] >= part[0]["SECUCODE"]
        ):
            raise ValueError("missing, overlapping or inconsistent statement pages")
        count = n
        rows.extend(part)
        versions.append(version)
    if len(rows) != count:
        raise ValueError("incomplete annual statement set")
    return tuple(rows), versions


def parse_year(raw_pages: list[str], report: str, year: int, exchange: str) -> tuple[dict, ...]:
    """Validate all pages from one statement, fiscal year and exchange in original order."""
    return _complete(raw_pages, report, year, exchange)[0]


def residuals(report: str, row: dict) -> dict[str, Decimal | None]:
    """Compute separate reconciliation checks, never insert them as reported items.

    Total profit less income tax is not parent profit. Cash change less
    operating, investing and financing flows can include other adjustments.
    """
    if report not in REPORTS:
        raise ValueError("unsupported annual statement")
    checks = {}
    try:
        with localcontext(Context(prec=128)) as ctx:
            ctx.traps[Inexact] = True
            for key, fields in _DIFFERENCES[report].items():
                first, *rest = (annual._amount(row[k]) for k in fields)
                checks[key] = None if first is None or None in rest else first-sum(rest)
    except (KeyError, DecimalException) as exc:
        raise ValueError("invalid reconciliation inputs") from exc
    return checks


def _digest(value) -> str:
    packed = json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str,
    )
    return sha256(packed.encode("utf-8")).hexdigest()


def evidence(raw_pages: list[str], report: str, year: int, exchange: str) -> dict:
    """Bind request, page bytes, provider observations and coverage without duplicating raw data."""
    rows, versions = _complete(raw_pages, report, year, exchange)
    pages = len(raw_pages)
    params = [request_params(report, year, exchange, p) for p in range(1, pages+1)]
    dates = [r["NOTICE_DATE"][:10] for r in rows]
    return dict(
        version=VERSION, report=report, year=year, exchange=exchange, pit_verified=False,
        revision_timestamps_available=False, page_size=PAGE_SIZE, pages=pages, count=len(rows),
        first=rows[0]["SECUCODE"], last=rows[-1]["SECUCODE"],
        notice_min=min(dates), notice_max=max(dates), page_versions=versions,
        states=dict(Counter(r["DATA_STATE"] for r in rows)),
        missing={k: sum(r[k] is None for r in rows) for k in NUMERIC[report]},
        page_sha256=[sha256(raw.encode("utf-8")).hexdigest() for raw in raw_pages],
        requests_sha256=_digest([HOST, PATH, params]),
        keys_sha256=_digest([(r["SECUCODE"], r["ORG_CODE"], r["REPORT_DATE"]) for r in rows]),
        rows_sha256=_digest(rows),
    )
