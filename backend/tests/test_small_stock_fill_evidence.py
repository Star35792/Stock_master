from datetime import date, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from scripts.research import audit_small_stock_fill_evidence as small

S = "600000.SH"
A = date(2026, 3, 9)
B, C = A+timedelta(days=1), A+timedelta(days=2)
FIRST, LAST = (S, B), (S, C)


def test_distinguish_common_receipts_from_distinct_account_fills():
    quotes = {
        (S, d): Row(
            trade_date=d, symbol=S, source_name="trusted_provider", selected_raw_id=i,
            quality_status="trusted", is_suspended=False, is_suspect=False, adjust_type="none",
            open=D(11), high=D(12), low=D(10), close=D(11), volume=D(100), amount=D(1100),
        ) for i, d in enumerate([A, B, C], 1)
    }
    receipt = dict(
        code="sh.600000", date=str(B), tradestatus="1", isST="0", adjustflag="3",
        open="11", high="12", low="10", close="11", preclose="11", volume="100", amount="1100",
    )
    paths = [{"x": [FIRST, LAST], "y": [FIRST]}, {"x": [], "y": [LAST]}]
    args = ([A, B, C], paths, Row(quotes=quotes, st_sales=set()))
    anchors = [
        dict(accounts={k: dict(base=dict(trades=len(v))) for k, v in row.items()}) for row in paths
    ]
    facts = {FIRST: receipt}
    audit = small.audit(*args, facts, anchors)
    assert audit["regular_missing"] == [LAST] and audit["unique"] == audit["regular_unique"] == 2
    assert audit["combined"]["counts"] == {"matched": 1} and audit["combined"]["missing"] == 1
    assert audit["phases"][0]["accounts"]["y"]["counts"] == {"matched": 1}
    assert audit["phases"][1]["accounts"]["y"]["missing"] == 1
    assert audit["phases"][1]["accounts"]["x"]["inferred"] == 0
    changed = small.audit(*args, {FIRST: dict(receipt, preclose="10")}, anchors)
    assert changed["combined"]["counts"] == {"previous_close": 1}
    assert changed["all_keys_sha256"] == audit["all_keys_sha256"]
    same, overlaps = small.merge_evidence(facts, {FIRST: dict(receipt, volume="100.0")})
    assert same == facts and overlaps == [FIRST]
    for mismatch in ({"isST": "1"}, {"preclose": "10"}, {"volume": "99"}):
        with pytest.raises(ValueError, match="conflicting"):
            small.merge_evidence(facts, {FIRST: receipt | mismatch})
    args[-1].st_sales.add(FIRST)
    assert small.audit(*args, facts, anchors)["combined"]["counts"] == {"status": 1}
    st = small.audit(*args, {FIRST: dict(receipt, isST="1")}, anchors)
    assert st["combined"]["counts"] == {"matched": 1} and st["warned_sales"] == [FIRST]
    paths[0]["x"].append(FIRST)
    with pytest.raises(ValueError, match="duplicate"):
        small.audit(*args, facts, anchors)


def test_distinguish_inferred_prices_and_fail_on_changed_fills():
    result = Row(trades=[Row(symbol=S, trade_date=d, side="sell") for d in (B, C)])
    inferred = Row(
        adjacent_keys={FIRST}, bands={FIRST: ("inferred_pre_close",)}, status={FIRST: "normal"},
    )
    inputs = Row(audit=Row(bands={FIRST: ("missing_reference",)}), events={})
    expected = dict(
        trades_sha256=small.replay.digest(result.trades), trades=2, origins={"adjacent_close": 1},
    )
    union = set()
    args = (union, inferred, inputs, result, expected, set())
    assert small.after_fills(*args) == [FIRST] and union == {FIRST}
    inferred.status[FIRST] = "st"
    assert small.after_fills(*args) == [FIRST] and args[-1] == {FIRST}
    result.trades[0].side = "buy"
    with pytest.raises(ValueError, match="unexpected"):
        small.after_fills(*args)
    result.trades[0].side = "sell"
    inputs.events[B] = {S: object()}
    with pytest.raises(ValueError, match="unexpected"):
        small.after_fills(*args)
    inputs.events.clear()
    result.trades.reverse()
    with pytest.raises(ValueError, match="changed"):
        small.after_fills(*args)


def test_bad_cutoff_or_archive_stops_before_accessing_data():
    with pytest.raises(ValueError, match="aware"):
        small.evidence(None, {B: {FIRST}}, datetime(2025, 1, 1))
    with pytest.raises(ValueError, match="unrecognized"):
        small.run(b"fake", b"fake")
