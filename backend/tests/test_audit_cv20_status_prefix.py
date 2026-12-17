import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256

import pytest

from scripts.ingest.collect_baostock_execution_evidence import Capture, Request
from scripts.research import audit_cv20_status_prefix as prefix
from scripts.research.observe_volume_stability_opening_cap import SHANGHAI

SIGNAL = date(2026, 12, 10)
OBSERVED = datetime(2026, 12, 10, 16, tzinfo=SHANGHAI)
CUTOFF = datetime(2026, 12, 11, 9, 15, tzinfo=SHANGHAI)
BATCH_START = OBSERVED + timedelta(seconds=5)
BATCH_END = BATCH_START + timedelta(seconds=5)
RANKED = [(f"60000{i}.SH", Decimal("0.02")) for i in range(1, 6)]


def test_untested_lower_ranks_do_not_change_the_confirmed_prefix():
    known = {"600001.SH": ("1", (21,)), "600002.SH": ("0", (22,)),
             "600003.SH": ("0", (23,))}
    result = prefix._ordered_prefix(RANKED, known, {}, picks=2)
    assert result["status"] == "conditional_prefix_resolved"
    assert result["non_st_symbols"] == ["600002.SH", "600003.SH"]
    assert result["untested_lower_ranks"] == 2
    assert [row["rank"] for row in result["prefix"]] == [1, 2, 3]


def test_missing_or_conflicting_better_rank_cannot_be_skipped():
    known = {"600001.SH": ("0", (21,)), "600003.SH": ("0", (23,)),
             "600004.SH": ("0", (24,))}
    result = prefix._ordered_prefix(RANKED, known, {}, picks=2)
    assert result["status"] == "unresolved_status_in_prefix"
    assert result["first_unresolved"]["rank"] == 2
    assert "non_st_symbols" not in result

    known["600002.SH"] = ("0", (22,))
    result = prefix._ordered_prefix(
        RANKED, known, {"600002.SH": "conflicting BaoStock ST evidence"}, picks=2,
    )
    assert result["first_unresolved"] == {
        "rank": 2, "symbol": "600002.SH", "reason": "conflicting BaoStock ST evidence",
    }


def _response():
    request = Request("600001.SH", SIGNAL, SIGNAL, "d")
    row = [str(SIGNAL), request.vendor_code, "10.00", "10.6", "9.9", "10.1", "10.0",
           "6000000", "60000000", "3", "1", "0"]
    capture = Capture(request, OBSERVED, request.fields.split(","), [row], "0", "")
    payload = json.dumps(
        capture.payload(), ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )
    digest = sha256(payload.encode()).hexdigest()
    params = json.dumps({**request.parameters(), "response_sha256": digest,
                         "observed_at_utc": OBSERVED.isoformat()})
    return payload, digest, params


def test_baostock_witness_requires_immutable_source_and_timely_batch():
    payload, digest, params = _response()
    result = prefix._status_row(
        payload, digest, params, SIGNAL, "600001.SH", BATCH_START, BATCH_END, CUTOFF,
    )
    assert result is not None and result["isST"] == "0"
    assert prefix._status_row(
        payload, digest, params, SIGNAL, "600001.SH", BATCH_START, CUTOFF, CUTOFF,
    ) is None
    with pytest.raises(ValueError, match="digest mismatch"):
        prefix._status_row(payload.replace('"10.00"', '"10.10"'), digest, params,
                           SIGNAL, "600001.SH", BATCH_START, BATCH_END, CUTOFF)
    with pytest.raises(ValueError, match="request and batch metadata conflict"):
        prefix._status_row(payload, digest, params.replace('"600001.SH"', '"600002.SH"'),
                           SIGNAL, "600001.SH", BATCH_START, BATCH_END, CUTOFF)


def test_witness_requires_exact_values_and_an_explicit_tradable_status():
    payload, digest, params = _response()
    row = prefix._status_row(
        payload, digest, params, SIGNAL, "600001.SH", BATCH_START, BATCH_END, CUTOFF,
    )
    assert row is not None
    price = tuple(Decimal(row[key]) for key in prefix.PRICE_FIELDS)
    assert prefix._compare_status(row, (*price, None)) == "0"
    with pytest.raises(ValueError, match="price or volume fields differ"):
        prefix._compare_status({**row, "amount": "59999999"}, (*price, None))
    with pytest.raises(ValueError, match="trading or ST field is unavailable"):
        prefix._compare_status({**row, "tradestatus": "0"}, (*price, None))
    with pytest.raises(ValueError, match="trading or ST field is unavailable"):
        prefix._compare_status({**row, "isST": ""}, (*price, None))
    with pytest.raises(ValueError, match="market status conflict"):
        prefix._compare_status(row, (*price, "delisting"))
