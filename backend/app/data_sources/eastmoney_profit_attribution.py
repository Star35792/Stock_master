"""One exact GINCOME annual row per previously flagged accounting residual."""

from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from app.data_sources import eastmoney, eastmoney_direct_profit as direct

SCOPE = (
    *(("600188.SH", y) for y in range(2016, 2026)),
    *(("000063.SZ", y) for y in range(2016, 2021)),
    ("000663.SZ", 2016), ("002766.SZ", 2016), ("002807.SZ", 2016),
    ("605398.SH", 2021), ("603685.SH", 2022),
)
EXTRA = (
    "NETPROFIT_OTHER", "NETPROFIT_BALANCE", "EFFECT_TP_OTHER",
    "EFFECT_NETPROFIT_OTHER", "EFFECT_NETPROFIT_BALANCE",
    # This is a separate, directly reported diagnostic column. It is not
    # evidence for EFFECT_TP_BALANCE, which the provider rejected (code 9501).
    "TOTAL_PROFIT_BALANCE",
)
DISCOVERY = ("600188.SH", 2016)
MAX_BYTES = 25_000


def request_params(symbol: str, year: int) -> dict:
    if type(symbol) is not str or type(year) is not int or (symbol, year) not in SCOPE:
        raise ValueError("outside the profit residual audit")
    params = direct.request_params(year, symbol[-2:], 1)
    return {
        **params,
        "columns": "ALL" if (symbol, year) == DISCOVERY else ",".join((*direct.COLUMNS, *EXTRA)),
        "filter": (
            f'(SECURITY_TYPE_CODE="{direct.annual._A_SHARE}")(SECUCODE="{symbol}")'
            f"(REPORT_DATE='{year}-12-31')"
        ),
        "pageSize": 1,
    }


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def fetch(symbol: str, year: int) -> str:
    """No retries, no redirect, one bounded public HTTPS response."""
    query = urlencode(request_params(symbol, year))
    url = f"{direct.bulk.HOST}{direct.bulk.PATH}?{query}"
    req = Request(url, headers=eastmoney._HEADERS, method="GET")
    with build_opener(_NoRedirect()).open(req, timeout=15) as response:
        if response.status != 200:
            raise ValueError("unexpected HTTP status")
        data = response.read(MAX_BYTES + 1)
    if not data or len(data) > MAX_BYTES:
        raise ValueError("invalid attribution response size")
    return data.decode("utf-8")


def _row(item, report, year, exchange):
    row = direct._row(item, report, year, exchange)
    if not item.keys() >= set(EXTRA):
        raise ValueError("missing attribution columns")
    for name in EXTRA:
        row[name] = direct.annual._amount(item[name])
    return row


def parse(raw: str, symbol: str, year: int) -> tuple[dict, str | None]:
    request_params(symbol, year)
    if type(raw) is not str or not 0 < len(raw.encode("utf-8")) <= MAX_BYTES:
        raise ValueError("invalid attribution response size")
    pages, count, rows, version = direct.bulk._page(
        raw, "INCOME", year, symbol[-2:], 1, decode_row=_row,
    )
    if pages != 1 or count != 1 or len(rows) != 1 or rows[0]["SECUCODE"] != symbol:
        raise ValueError("wrong or duplicated attribution row")
    return rows[0], version
