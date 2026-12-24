"""BaoStock security lifecycle and daily trading-status captures.

BaoStock exposes the only currently reachable source for historical
``tradestatus`` and ``isST`` flags and for the exchange delisting date
(``query_stock_basic.outDate``).  The SDK is a raw socket client; this module
only builds requests, parses the returned rows and validates their shape.
Storage and publication live in the ingest script so the adapter never writes
the trusted ``market`` layer.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime

SOURCE = "baostock"
BASIC_DATASET = "baostock_security_basic"
HISTORY_DATASET = "baostock_status_history"

BASIC_FIELDS = "code,code_name,ipoDate,outDate,type,status"
STATUS_FIELDS = "date,tradestatus,isST"
BASIC_FIELDS_LIST = BASIC_FIELDS.split(",")
STATUS_FIELDS_LIST = STATUS_FIELDS.split(",")

# Align with the earliest unadjusted bar kept by the warm layer.
STATUS_START = date(2016, 10, 26)

_VENDOR_CODE = re.compile(r"(sh|sz)\.([0-9]{6})\Z")
_SYMBOL = re.compile(r"([0-9]{6})\.(SH|SZ)\Z")
_MAX_BASIC_ROWS = 20_000
_MAX_STATUS_ROWS = 4_000


@dataclass(frozen=True)
class BasicCapture:
    observed_at: datetime
    fields: list[str]
    rows: list[list[str]]
    error_code: str
    error_message: str

    def payload(self) -> dict:
        return {
            "request": {"endpoint": "query_stock_basic", "fields": BASIC_FIELDS},
            "fields": self.fields,
            "rows": self.rows,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "observed_at_utc": self.observed_at.isoformat(),
        }


@dataclass(frozen=True)
class HistoryCapture:
    symbol: str
    start: date
    end: date
    observed_at: datetime
    fields: list[str]
    rows: list[list[str]]
    error_code: str
    error_message: str

    def payload(self) -> dict:
        return {
            "request": {
                "endpoint": "query_history_k_data_plus",
                "symbol": self.symbol,
                "code": vendor_code(self.symbol),
                "start_date": str(self.start),
                "end_date": str(self.end),
                "frequency": "d",
                "adjustflag": "3",
                "fields": STATUS_FIELDS,
            },
            "fields": self.fields,
            "rows": self.rows,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "observed_at_utc": self.observed_at.isoformat(),
        }


class _GuardedSocket:
    """Socket proxy that fails fast when the peer closes the connection.

    ``baostock.util.socketutil.send_msg`` loops ``recv`` until a CDATA
    terminator; a peer-closed socket returns ``b''`` immediately forever, so
    the loop never yields and the process spins at full CPU without error.
    """

    def __init__(self, sock) -> None:
        self._sock = sock

    def recv(self, size: int) -> bytes:
        data = self._sock.recv(size)
        if not data:
            raise ConnectionError("baostock peer closed the connection")
        return data

    def send(self, data: bytes) -> int:
        return self._sock.send(data)

    def close(self) -> None:
        self._sock.close()

    def __getattr__(self, name: str):
        return getattr(self._sock, name)


def guard_connection() -> bool:
    """Wrap the SDK's current session socket after a successful login."""
    from baostock.common import context

    sock = getattr(context, "default_socket", None)
    if sock is None:
        return False
    if not isinstance(sock, _GuardedSocket):
        context.default_socket = _GuardedSocket(sock)
    return True


def vendor_code(symbol: str) -> str:
    match = _SYMBOL.fullmatch(symbol)
    if match is None:
        raise ValueError(f"expected a normalized SH/SZ stock symbol: {symbol!r}")
    return f"{match.group(2).lower()}.{match.group(1)}"


def normalize_symbol(code: str) -> str:
    match = _VENDOR_CODE.fullmatch(code)
    if match is None:
        raise ValueError(f"unexpected BaoStock code: {code!r}")
    return f"{match.group(2)}.{match.group(1).upper()}"


def _day(value: str) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def usable_basic(capture: BasicCapture) -> bool:
    if capture.error_code != "0" or not capture.rows:
        return False
    if capture.fields != BASIC_FIELDS_LIST or len(capture.rows) > _MAX_BASIC_ROWS:
        return False
    seen: set[str] = set()
    for values in capture.rows:
        if len(values) != len(BASIC_FIELDS_LIST):
            return False
        code, name, listed, out_date, security_type, status = values
        if _VENDOR_CODE.fullmatch(code) is None or code in seen:
            return False
        if not name.strip() or security_type not in {"1", "2", "3", "4", "5"}:
            return False
        if status not in {"0", "1"}:
            return False
        listed_day = _day(listed)
        out_day = _day(out_date)
        if listed_day is None:
            return False
        if status == "0" and (out_day is None or out_day < listed_day):
            return False
        if status == "1" and out_date:
            return False
        seen.add(code)
    return True


def usable_history(capture: HistoryCapture) -> bool:
    if capture.error_code != "0" or not capture.rows:
        return False
    if capture.fields != STATUS_FIELDS_LIST or len(capture.rows) > _MAX_STATUS_ROWS:
        return False
    previous: date | None = None
    for values in capture.rows:
        if len(values) != len(STATUS_FIELDS_LIST):
            return False
        raw_date, tradestatus, is_st = values
        day = _day(raw_date)
        if day is None or not capture.start <= day <= capture.end:
            return False
        if previous is not None and day <= previous:
            return False
        if tradestatus not in {"0", "1"} or is_st not in {"0", "1"}:
            return False
        previous = day
    return True


def fetch_basic(sdk) -> BasicCapture:
    rows: list[list[str]] = []
    fields: list[str] = []
    error_code, error_message = "0", ""
    try:
        result = sdk.query_stock_basic()
        fields = list(result.fields or [])
        while result.error_code == "0" and result.next():
            if len(rows) >= _MAX_BASIC_ROWS:
                raise ValueError("bounded basic response limit reached")
            rows.append(result.get_row_data())
        error_code = str(result.error_code)
        if error_code != "0":
            error_message = (result.error_msg or "")[:300]
    except Exception as exc:  # noqa: BLE001 - preserve the failure as evidence
        error_code, error_message = "local_error", type(exc).__name__
    return BasicCapture(datetime.now(UTC), fields, rows, error_code, error_message)


def fetch_history(sdk, symbol: str, start: date, end: date) -> HistoryCapture:
    code = vendor_code(symbol)
    rows: list[list[str]] = []
    fields: list[str] = []
    error_code, error_message = "0", ""
    try:
        result = sdk.query_history_k_data_plus(
            code,
            STATUS_FIELDS,
            start_date=str(start),
            end_date=str(end),
            frequency="d",
            adjustflag="3",
        )
        fields = list(result.fields or [])
        while result.error_code == "0" and result.next():
            if len(rows) >= _MAX_STATUS_ROWS:
                raise ValueError("bounded status response limit reached")
            rows.append(result.get_row_data())
        error_code = str(result.error_code)
        if error_code != "0":
            error_message = (result.error_msg or "")[:300]
    except Exception as exc:  # noqa: BLE001 - preserve the failure as evidence
        error_code, error_message = "local_error", type(exc).__name__
    return HistoryCapture(
        symbol, start, end, datetime.now(UTC), fields, rows, error_code, error_message
    )


__all__ = [
    "BASIC_DATASET",
    "BASIC_FIELDS",
    "BASIC_FIELDS_LIST",
    "HISTORY_DATASET",
    "SOURCE",
    "STATUS_FIELDS",
    "STATUS_FIELDS_LIST",
    "STATUS_START",
    "BasicCapture",
    "HistoryCapture",
    "fetch_basic",
    "fetch_history",
    "guard_connection",
    "normalize_symbol",
    "usable_basic",
    "usable_history",
    "vendor_code",
]
