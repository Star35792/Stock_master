"""Targeted, annual F10 observations for unresolved Shanghai/Shenzhen issuer-years.

The three paths below belong to the same supplier as DMSK. Reporting dates,
notice dates, provider update dates and the caller's capture time are distinct.
The type selects a statement layout, never eligibility for a historical portfolio.
"""

import json
import re
from datetime import datetime
from decimal import Decimal, DecimalException

from app.data_sources import eastmoney, eastmoney_annual as annual
from app.market.stock_board import StockBoard, stock_board

VERSION = "eastmoney_missing_annual_v1"
HOST = "https://emweb.securities.eastmoney.com"
_ROOT = "/PC_HSF10/NewFinanceAnalysis/"
PATHS = {
    "income": _ROOT+"lrbAjaxNew",
    "cash_flow": _ROOT+"xjllbAjaxNew",
    "balance": _ROOT+"zcfzbAjaxNew",
}
KINDS = tuple(PATHS)
COMPANY_TYPES = {"证券": 1, "保险": 2, "银行": 3, "通用": 4}
MAX_BYTES, MAX_YEARS = 2_000_000, 5
_OBJECT = (
    "System.Object, mscorlib, Version=4.0.0.0, Culture=neutral, PublicKeyToken=b77a5c561934e089"
)
_EMPTY = {"$types": {_OBJECT: "1"}, "$type": "1"}
_KEYS = (
    "SECUCODE", "SECURITY_CODE", "SECURITY_TYPE_CODE", "ORG_CODE", "ORG_TYPE", "REPORT_DATE",
    "REPORT_TYPE", "NOTICE_DATE", "UPDATE_DATE", "CURRENCY",
)
NUMERIC = {
    "income": (
        "TOTAL_OPERATE_INCOME", "OPERATE_INCOME", "OPERATE_PROFIT", "TOTAL_PROFIT",
        "INCOME_TAX", "NETPROFIT", "PARENT_NETPROFIT", "DEDUCT_PARENT_NETPROFIT", "BASIC_EPS",
    ),
    "cash_flow": (
        "NETCASH_OPERATE", "NETCASH_INVEST", "NETCASH_FINANCE", "RATE_CHANGE_EFFECT",
        "CCE_ADD", "BEGIN_CCE", "END_CCE",
    ),
    "balance": (
        "TOTAL_ASSETS", "TOTAL_LIABILITIES", "TOTAL_EQUITY", "TOTAL_PARENT_EQUITY",
        "MONETARYFUNDS",
    ),
}


def request_params(
    kind: str, symbol: str, years: tuple[int, ...], *, company_type: int = 4,
) -> dict:
    """Use one original symbol, one table layout and up to five descending annual dates."""
    if (
        kind not in KINDS or type(company_type) is not int
        or company_type not in COMPANY_TYPES.values()
        or not isinstance(symbol, str) or not re.fullmatch(r"[0-9]{6}\.(SH|SZ)", symbol)
        or stock_board(symbol) not in (StockBoard.SH_MAIN, StockBoard.SZ_MAIN)
        or not isinstance(years, tuple) or not 1 <= len(years) <= MAX_YEARS
        or any(type(y) is not int or not 2016 <= y <= 2025 for y in years)
        or list(years) != sorted(set(years), reverse=True)
    ):
        raise ValueError("invalid missing annual statement request")
    return dict(
        companyType=company_type, reportDateType=1, reportType=1,
        dates=",".join(f"{y}-12-31" for y in years), code=symbol[-2:]+symbol[:6],
    )


def fetch(kind: str, symbol: str, years: tuple[int, ...], *, company_type: int = 4) -> str:
    """One bounded request. The caller owns the retry budget and raw archive."""
    params = request_params(kind, symbol, years, company_type=company_type)
    _, raw = eastmoney.EastmoneyDataSource(retries=0)._get_json_with_raw(
        HOST, PATHS[kind], params, max_bytes=MAX_BYTES,
    )
    return raw


def _row(item: dict, kind: str, symbol: str, years: tuple[int, ...], company_type: int) -> dict:
    if not isinstance(item, dict) or not item.keys() >= set(_KEYS):
        raise ValueError("missing F10 statement identity")
    row = {k: item[k] for k in _KEYS}
    issuer, org = row["ORG_CODE"], row["ORG_TYPE"]
    # Income layout 4 is a common projection that also reports the actual
    # organization type. Balance and cash-flow use the corresponding layout.
    if (
        row["SECUCODE"] != symbol or row["SECURITY_CODE"] != symbol[:6]
        or row["SECURITY_TYPE_CODE"] != annual._A_SHARE or row["CURRENCY"] != "CNY"
        or not isinstance(issuer, str) or not re.fullmatch("[0-9]+", issuer)
        or not isinstance(org, str) or org not in COMPANY_TYPES
        or (kind != "income" or company_type != 4) and company_type != COMPANY_TYPES[org]
    ):
        raise ValueError("different F10 security, issuer, layout or currency")
    end = row["REPORT_DATE"]
    if (
        row["REPORT_TYPE"] != "年报" or not isinstance(end, str)
        or end[:10] not in {f"{y}-12-31" for y in years}
        or end not in (end[:10], end[:10]+" 00:00:00")
    ):
        raise ValueError("incorrect annual F10 period")
    for key in ("NOTICE_DATE", "UPDATE_DATE"):
        value = row[key]
        if key == "UPDATE_DATE" and value is None:
            continue
        if (
            not isinstance(value, str) or not annual._TIME.fullmatch(value)
            or datetime.fromisoformat(value).date().isoformat() < end[:10]
        ):
            raise ValueError(f"invalid F10 {key}")
    for key in NUMERIC[kind]:
        # Banks do not expose MONETARYFUNDS, and the three financial
        # institution income layouts expose OPERATE_INCOME separately.
        absent = (
            key == "MONETARYFUNDS" and company_type == 3
            or key == "TOTAL_OPERATE_INCOME" and company_type != 4
        )
        if key not in item and not absent:
            raise ValueError(f"missing F10 field {key}")
        row[key] = annual._amount(item.get(key))
    return row


def parse(
    raw: str, kind: str, symbol: str, years: tuple[int, ...], *, company_type: int = 4,
) -> tuple[dict, ...]:
    """Return exactly one row per received year. Missing years remain explicit set differences."""
    request_params(kind, symbol, years, company_type=company_type)
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_BYTES:
        raise ValueError("invalid F10 response size or type")
    try:
        value = json.loads(
            raw, parse_float=Decimal, parse_constant=annual._invalid_constant,
            object_pairs_hook=annual._unique,
        )
        if value == _EMPTY:
            return ()
        if not isinstance(value, dict) or not isinstance(value.get("data"), list):
            raise ValueError("unrecognized F10 response")
        items = value["data"]
        if (
            type(value.get("count")) is not int or not value["count"] == len(items) <= len(years)
            or type(value.get("pages")) is not int
            or value["pages"] not in ((1,) if items else (0, 1))
            or value.get("success", True) is not True
            or type(value.get("code", 0)) is not int or value.get("code", 0) != 0
        ):
            raise ValueError("invalid F10 response pagination")
        rows = tuple(_row(item, kind, symbol, years, company_type) for item in items)
    except DecimalException as exc:
        raise ValueError("invalid F10 financial amount") from exc
    periods = [row["REPORT_DATE"][:10] for row in rows]
    if periods != sorted(set(periods), reverse=True) or len({r["ORG_CODE"] for r in rows}) > 1:
        raise ValueError("duplicate, misordered or mixed-issuer F10 reports")
    return rows
