"""HiThink annual A-share statements. One bounded request, no retries or database writes."""

import json
import re
from datetime import date
from decimal import Decimal, DecimalException
from http.client import HTTPException
from types import MappingProxyType
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from app.data_sources.hithink import HithinkFinanceDataSource, _date_to_ms

BASE_URL = "https://fuyao.aicubes.cn"
PATHS = MappingProxyType({
    "income": "/api/a-share/financials/income-statements-batch",
    "balance": "/api/a-share/financials/balance-sheets-batch",
    "cash_flow": "/api/a-share/financials/cash-flow-statements-batch",
})
MAX_BYTES = 1_048_576
_SYMBOL = re.compile(r"[0-9]{6}\.(?:SH|SZ|BJ)")
_META = {
    "thscode", "ticker", "period", "fiscal_year", "fiscal_period", "currency",
    "report_date_ms", "period_end_ms",
}
_FIELDS = {
    "income": {
        "operating_income", "operating_costs", "operating_expenses", "sales_fee", "manage_fee",
        "research_and_development_expenses", "operating_profit", "interest_expenses",
        "profit_total", "income_tax_expense", "net_profit", "parent_holder_net_profit", "basic_eps",
    },
    "balance": {
        "assets_total", "total_current_assets", "non_current_nets_total", "cash",
        "accounts_receivable", "total_debt", "holder_equity_total",
    },
    "cash_flow": {
        "act_cash_flow_net", "invest_cash_flow_net", "financing_cash_flow_net",
        "pay_fixed_assets_etc_cash", "pay_dividends_profits_interest_cash",
        "cash_equivalents_net_addition",
    },
}
_CODES = {
    2001: "unauthorized", 2003: "forbidden", 3001: "no_symbols",
    3002: "not_ready", 3004: "no_symbols",
}


class BatchError(RuntimeError):
    """Only stable local reasons cross the boundary. Do not persist upstream exception text."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def request_params(
    kind: str, symbols: tuple[str, ...], start_year: int, end_year: int,
) -> dict[str, str | int]:
    """Safe to record. Both bounds are Shanghai midnight and filter fiscal period ends."""
    if not isinstance(kind, str) or kind not in PATHS:
        raise BatchError("invalid_kind")
    if (
        not isinstance(symbols, tuple) or not 1 <= len(symbols) <= 10
        or any(not isinstance(s, str) or not _SYMBOL.fullmatch(s) for s in symbols)
        or len(set(symbols)) != len(symbols)
    ):
        raise BatchError("invalid_symbols")
    if (
        type(start_year) is not int or type(end_year) is not int
        or not 1971 <= start_year <= end_year <= 9999 or end_year - start_year >= 10
    ):
        raise BatchError("invalid_years")
    return {
        "thscodes": ",".join(symbols), "period": "annual",
        "start": _date_to_ms(date(start_year, 1, 1)),
        "end": _date_to_ms(date(end_year, 12, 31)),
    }


def _unique(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise BatchError("duplicate_key")
    return values


def _nonfinite(_):
    raise BatchError("invalid_number")


def _decode(raw: str) -> dict:
    if not isinstance(raw, str):
        raise BatchError("invalid_text")
    try:
        if len(raw) > MAX_BYTES or len(raw.encode("utf-8")) > MAX_BYTES:
            raise BatchError("response_too_large")
        payload = json.loads(
            raw, object_pairs_hook=_unique, parse_float=Decimal, parse_constant=_nonfinite,
        )
    except (ValueError, DecimalException, RecursionError):
        raise BatchError("invalid_json") from None
    if not isinstance(payload, dict) or type(payload.get("code")) is not int:
        raise BatchError("invalid_envelope")
    code = payload["code"]
    if code == 4001:
        message = payload.get("message")
        if isinstance(message, str) and "daily_limited" in message.lower():
            raise BatchError("daily_limited")
        raise BatchError("rate_limited")
    if code:
        raise BatchError(_CODES.get(code, "upstream_error"))
    return payload


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _read(response) -> str:
    status = response.getcode()
    if status == 429:
        # A throttled endpoint may return plain text or HTML instead of an API envelope.
        body = response.read(MAX_BYTES + 1)
        raise BatchError("daily_limited" if b"daily_limited" in body.lower() else "rate_limited")
    if 300 <= status < 400:
        raise BatchError("redirect")
    if status != 200:
        raise BatchError({401: "unauthorized", 403: "forbidden"}.get(status, "http_error"))
    body = response.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise BatchError("response_too_large")
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        raise BatchError("invalid_utf8") from None


def fetch(kind: str, symbols: tuple[str, ...], start_year: int, end_year: int) -> str:
    """Return the original UTF-8 success body for raw capture. Never retry a daily limit."""
    params = request_params(kind, symbols, start_year, end_year)
    source = HithinkFinanceDataSource()
    if source.base_url != BASE_URL:
        raise BatchError("invalid_base_url")
    key = source.api_key
    if not isinstance(key, str) or not re.fullmatch(r"[!-~]+", key):
        raise BatchError("invalid_api_key")
    timeout = source.timeout_seconds
    if type(timeout) is not int or timeout <= 0:
        raise BatchError("invalid_timeout")
    request = Request(f"{BASE_URL}{PATHS[kind]}?{urlencode(params)}", method="GET")
    request.add_unredirected_header("X-api-key", key)
    opener = build_opener(_NoRedirect())
    try:
        try:
            response = opener.open(request, timeout=timeout)
        except HTTPError as error:
            response = error
        with response:
            raw = _read(response)
    except TimeoutError:
        raise BatchError("timeout") from None
    except URLError as error:
        reason = "timeout" if isinstance(error.reason, TimeoutError) else "network_error"
        raise BatchError(reason) from None
    except (OSError, HTTPException, ValueError, OverflowError):
        raise BatchError("network_error") from None
    _decode(raw)
    return raw


def _row(row, kind, symbol, start_year, previous_year):
    if (
        not isinstance(row, dict) or not _META.issubset(row)
        or row["thscode"] != symbol or row["ticker"] != symbol[:6]
        or row["period"] != "annual" or row["fiscal_period"] != "FY" or row["currency"] != "CNY"
    ):
        raise BatchError("invalid_statement")
    year = row["fiscal_year"]
    end, reported = row["period_end_ms"], row["report_date_ms"]
    # Disclosure can be substantially later than the period end. Neither timestamp
    # establishes when this particular revision first became available.
    if (
        type(year) is not int or not start_year <= year < previous_year
        or type(end) is not int or end != _date_to_ms(date(year, 12, 31))
        or type(reported) is not int or not end <= reported <= 253402271999999
    ):
        raise BatchError("invalid_dates")
    metrics = row.keys() - _META
    if not metrics or not metrics <= _FIELDS[kind]:
        raise BatchError("invalid_fields")
    for field in metrics:
        value = row[field]
        if value is None:
            continue
        if type(value) not in (int, Decimal) or not Decimal(value).is_finite():
            raise BatchError("invalid_number")
        row[field] = Decimal(value)
    return year


def parse(
    raw: str, kind: str, symbols: tuple[str, ...], start_year: int, end_year: int,
) -> dict[str, tuple[dict, ...]]:
    """Preserve provider order, nulls and original names. Missing key = omitted, () = empty."""
    request_params(kind, symbols, start_year, end_year)
    data = _decode(raw).get("data")
    groups = data.get("item") if isinstance(data, dict) else None
    if not isinstance(groups, list) or not 1 <= len(groups) <= len(symbols):
        raise BatchError("invalid_groups")
    result = {}
    previous = -1
    for group in groups:
        if not isinstance(group, dict) or not {"thscode", "timestamp", "item"}.issubset(group):
            raise BatchError("invalid_group")
        symbol, stamp, rows = group["thscode"], group["timestamp"], group["item"]
        if symbol not in symbols or symbols.index(symbol) <= previous or not isinstance(rows, list):
            raise BatchError("invalid_group")
        previous = symbols.index(symbol)
        bound = end_year + 1
        for row in rows:
            bound = _row(row, kind, symbol, start_year, bound)
        if rows:
            if type(stamp) is not int or stamp != rows[0]["period_end_ms"]:
                raise BatchError("invalid_timestamp")
        elif stamp is not None:
            raise BatchError("invalid_timestamp")
        result[symbol] = tuple(rows)
    return result
