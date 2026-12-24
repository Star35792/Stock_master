from dataclasses import replace
from datetime import UTC, date, datetime

import pytest

from app.data_sources.baostock_status import (
    BASIC_FIELDS_LIST,
    STATUS_FIELDS_LIST,
    BasicCapture,
    HistoryCapture,
    _GuardedSocket,
    normalize_symbol,
    usable_basic,
    usable_history,
    vendor_code,
)
from scripts.ingest.collect_baostock_status_history import _universe

NOW = datetime(2026, 12, 22, 8, 0, tzinfo=UTC)
START = date(2016, 10, 26)
END = date(2026, 12, 21)


def test_symbol_mapping_round_trip_and_rejects_bj() -> None:
    assert vendor_code("600519.SH") == "sh.600519"
    assert vendor_code("000001.SZ") == "sz.000001"
    assert normalize_symbol("sh.600519") == "600519.SH"
    assert normalize_symbol("sz.000001") == "000001.SZ"
    with pytest.raises(ValueError):
        vendor_code("920001.BJ")
    with pytest.raises(ValueError):
        normalize_symbol("bj.920001")


def test_basic_capture_validates_delist_dates_and_duplicates() -> None:
    rows = [
        ["sh.600519", "贵州茅台", "2001-08-27", "", "1", "1"],
        ["sh.600695", "退市绿庭", "1993-11-22", "2022-06-14", "1", "0"],
    ]
    capture = BasicCapture(NOW, list(BASIC_FIELDS_LIST), rows, "0", "")
    assert usable_basic(capture)
    assert not usable_basic(replace(capture, rows=[rows[0], rows[0]]))
    assert not usable_basic(replace(capture, rows=[["sh.600519", "x", "2001-08-27", "", "1", "1"],
                                                  ["sh.600519", "y", "2001-08-27", "", "1", "1"]]))
    assert not usable_basic(replace(
        capture, rows=[["sh.600695", "x", "1993-11-22", "1990-01-01", "1", "0"]]
    ))
    assert not usable_basic(replace(
        capture, rows=[["sh.600519", "x", "2001-08-27", "2020-01-01", "1", "1"]]
    ))
    assert not usable_basic(replace(
        capture, rows=[["sh.600695", "x", "1993-11-22", "", "1", "0"]]
    ))
    assert not usable_basic(replace(capture, error_code="local_error"))


def test_history_capture_requires_ordered_rows_and_matching_code() -> None:
    rows = [
        ["2026-12-17", "1", "0"],
        ["2026-12-18", "0", "1"],
    ]
    capture = HistoryCapture("600519.SH", START, END, NOW, list(STATUS_FIELDS_LIST), rows, "0", "")
    assert usable_history(capture)
    assert not usable_history(replace(capture, rows=list(reversed(rows))))
    assert not usable_history(replace(capture, rows=[rows[0], rows[0]]))
    assert not usable_history(replace(capture, rows=[["2026-12-18", "2", "0"]]))
    assert not usable_history(replace(capture, rows=[["2026-12-18", "1", "0"],
                                                      ["2026-12-17", "1", "0"]]))
    assert not usable_history(replace(capture, rows=[]))
    assert not usable_history(replace(capture, rows=[["2016-10-25", "1", "0"]]))


def test_universe_keeps_recent_delisted_and_skips_pre_window_codes() -> None:
    rows = [
        ["sh.600519", "贵州茅台", "2001-08-27", "", "1", "1"],
        ["sh.600695", "退市绿庭", "1993-11-22", "2022-06-14", "1", "0"],
        ["sh.600001", "邯郸钢铁", "1998-01-22", "2009-12-29", "1", "0"],
        ["sh.000001", "上证指数", "1991-07-15", "", "2", "1"],
    ]
    assert _universe(rows, START, END) == ["600519.SH", "600695.SH"]


def test_guarded_socket_raises_when_peer_closes() -> None:
    class Peer:
        def __init__(self, chunks: list[bytes]) -> None:
            self.chunks = chunks

        def recv(self, _size: int) -> bytes:
            return self.chunks.pop(0)

    sock = _GuardedSocket(Peer([b"abc", b""]))
    assert sock.recv(3) == b"abc"
    with pytest.raises(ConnectionError):
        sock.recv(3)
