"""Listing-board classification for the A-share research universe."""

from enum import StrEnum


class StockBoard(StrEnum):
    SH_MAIN = "sh_main"
    SZ_MAIN = "sz_main"
    CHINEXT = "chinext"
    STAR = "star"
    BSE = "bse"


_BOARD_PREFIXES = {
    "SH": ((StockBoard.SH_MAIN, ("600", "601", "603", "605")), (StockBoard.STAR, ("688",))),
    "BJ": ((StockBoard.BSE, ("43", "83", "87", "88", "920")),),
}


def stock_board(symbol: str) -> StockBoard | None:
    code, _, exchange = symbol.upper().partition(".")
    if len(code) == 6 and code.isascii() and code.isdecimal():
        if exchange == "SZ":
            if "300000" <= code <= "309799":
                return StockBoard.CHINEXT
            if "001001" <= code <= "001199":
                return None  # Depositary receipts, outside the ordinary-share pool.
            if "000001" <= code <= "004999":
                return StockBoard.SZ_MAIN
        for board, prefixes in _BOARD_PREFIXES.get(exchange, ()):
            if code.startswith(prefixes):
                return board
    return None


def filter_security_types_by_board(
    security_types: dict[str, str], allowed_boards: set[StockBoard] | None,
) -> dict[str, str]:
    if allowed_boards is None:
        return {symbol.upper(): kind for symbol, kind in security_types.items()}
    return {
        symbol.upper(): kind for symbol, kind in security_types.items()
        if kind == "stock" and stock_board(symbol) in allowed_boards
    }
