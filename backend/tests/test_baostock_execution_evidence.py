from dataclasses import replace
from datetime import UTC, date, datetime

import pytest

from scripts.ingest.collect_baostock_execution_evidence import (
    MINUTE_FIELDS,
    Capture,
    Request,
    _usable,
)

DAY = date(2026, 11, 20)


def test_five_minute_response_checks_market_identity_and_duplicate_timestamps() -> None:
    request = Request("601998.SH", DAY, DAY, "5")
    first = [str(DAY), "20261120093500000", "sh.601998", "9.40", "9.47", "9.40", "9.42",
             "6893600", "64950228.0000", "3"]
    capture = Capture(request, datetime(2026, 11, 25, tzinfo=UTC), MINUTE_FIELDS.split(","),
                      [first], "0", "")
    assert _usable(capture)
    assert not _usable(replace(capture, rows=[first, first]))
    assert not _usable(replace(capture, rows=[[first[0], "20261121093500000", *first[2:]]]))
    assert not _usable(replace(capture, rows=[[first[0], first[1], "sz.001998", *first[3:]]]))
    assert not _usable(replace(capture, error_code="network_error"))
    assert "observed_at" not in capture.payload()


def test_request_caps_minute_scope_and_keeps_explicit_unadjusted_parameters() -> None:
    with pytest.raises(ValueError, match="one session"):
        Request("601998.SH", DAY, date(2026, 11, 23), "5")
    request = Request("300096.SZ", DAY, date(2026, 11, 23), "d")
    assert request.parameters()["code"] == "sz.300096"
    assert request.parameters()["adjustflag"] == "3"
    assert request.fields.endswith(",tradestatus,isST")
