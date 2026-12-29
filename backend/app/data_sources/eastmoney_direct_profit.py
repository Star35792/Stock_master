"""Annual F10 consolidated profit as reported. The provider also supplies DMSK."""

from app.data_sources import (
    eastmoney,
    eastmoney_annual as annual,
    eastmoney_missing as f10,
    eastmoney_statements as bulk,
)
from app.market.stock_board import stock_board

REPORT = "RPT_F10_FINANCE_GINCOME"
MINORITY = "MINORITY_INTEREST"  # Income statement share of profit, not minority equity.
COLUMNS = (*f10._KEYS, *f10.NUMERIC["income"], MINORITY)
MAX_BYTES = 750_000


def request_params(year, exchange, page):
    query = bulk.request_params("INCOME", year, exchange, page)
    query.update(reportName=REPORT, columns=",".join(COLUMNS))
    return query


def fetch(year, exchange, page):
    _, raw = eastmoney.EastmoneyDataSource(retries=0)._get_json_with_raw(
        bulk.HOST, bulk.PATH, request_params(year, exchange, page), max_bytes=MAX_BYTES,
    )
    return raw


def _row(item, report, year, exchange):
    if not isinstance(item, dict) or not item.keys() >= set(COLUMNS) or report != "INCOME":
        raise ValueError("missing direct profit fields")
    symbol = item["SECUCODE"]
    low, high, board = bulk._SCOPE[exchange]
    if (
        not isinstance(symbol, str) or len(symbol) != 9 or not symbol[:6].isascii()
        or not symbol[:6].isdigit() or not symbol.endswith("."+exchange)
        or not low <= symbol[:6] <= high or stock_board(symbol) != board
    ):
        raise ValueError("wrong main-board direct profit symbol")
    row = f10._row(item, "income", symbol, (year,), 4)
    row[MINORITY] = annual._amount(item[MINORITY])
    return row


def parse(raw, year, exchange, page):
    if not isinstance(raw, str) or not 0 < len(raw.encode()) <= MAX_BYTES:
        raise ValueError("invalid direct profit size")
    return bulk._page(raw, "INCOME", year, exchange, page, decode_row=_row)
