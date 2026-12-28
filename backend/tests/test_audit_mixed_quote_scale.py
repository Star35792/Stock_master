import json
from copy import deepcopy
from datetime import date
from decimal import Decimal as D
from hashlib import sha256

import pytest

from scripts.research import audit_mixed_quote_scale as audit

SYMBOL = "000528.SZ"
DAY = date(2024, 4, 11)


@pytest.mark.parametrize("stress", [False, True])
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("symbol,first,second", [
    (SYMBOL, "9.77", "9.7700"), ("512480.SH", "1.1210", "1.121"),
])
def test_fill_precision_follows_the_current_request_not_the_previous_quote(
    stress, side, symbol, first, second,
):
    audit.orders._cached_quote.cache_clear()
    quotes = [audit.orders.quote(stress, symbol, DAY, side, D(p), 300)
              for p in [first, second, first]]
    assert quotes[0] == quotes[1] == quotes[2]
    assert [str(q.fill_price) for q in quotes] == [first, second, first]
    assert audit.orders._cached_quote.cache_info().hits == 2


def test_cache_cannot_turn_wrong_types_into_approved_trade_inputs():
    args = (False, SYMBOL, DAY, "sell")
    audit.orders.quote(*args, D("10.00"), 1)
    for amount, quantity in [(10, 1), (D(10), True), (D("NaN"), 1)]:
        with pytest.raises(ValueError):
            audit.orders.quote(*args, amount, quantity)


def fixture(monkeypatch, *, trace=True):
    def digest(x):
        return sha256(audit.encoded(x)).hexdigest()

    before = [["2024-04-10", str(DAY), SYMBOL, -300, "8.88", "9.77"]]
    after = [[*before[0][:5], "9.7700"]]
    key = dict(name="blend", interval=20, offset=0, supplemental=False, stress=False)
    old = audit.ledger.replay.digest(before)
    new = audit.ledger.replay.digest(after)
    row = dict(**key, trades=1, fills_sha256=old, cash="8338.02")
    if trace:
        row["trace"] = dict(fills=before)
    span = dict(start="2024-01-05", sessions=240)
    source = dict(continuous=dict(**span, accounts=[row]), windows=[])
    change = dict(
        **key, **span, archived=old, precise=new, trades=1,
        observations=[dict(i=0, symbol=SYMBOL, day=str(DAY), cached="9.77", observed="9.7700")],
    )
    proof = dict(
        version=audit.VERSION, research_only=True, pit_verified=False, source_sha256=digest(source),
        completed=1, executions=1, changes=[change],
    )
    monkeypatch.setattr(audit, "BODY", digest(source))
    monkeypatch.setattr(audit, "HASH", digest(proof))
    return source, proof


@pytest.mark.parametrize("trace", [True, False])
def test_pinned_witness_only_changes_a_copy_and_reconciles_cardinality(monkeypatch, trace):
    source, receipt = fixture(monkeypatch, trace=trace)
    preserved = deepcopy(source)
    checked = audit.reconcile(source, receipt)
    assert source == preserved
    row = checked["continuous"]["accounts"][0]
    assert row["fills_sha256"] == receipt["changes"][0]["precise"] and row["cash"] == "8338.02"
    if trace:
        assert row["trace"]["fills"][0][5] == "9.7700"
    receipt["changes"][0]["precise"] = "different"
    with pytest.raises(ValueError, match="original first experiment"):
        audit.reconcile(source, receipt)
    assert source == preserved


@pytest.mark.parametrize("field,value", [
    ("i", 1), ("day", "2024-04-12"), ("symbol", "600000.SH"),
    ("cached", "9.770"), ("observed", "9.7800"), ("observed", "9.77000"),
])
def test_even_a_newly_pinned_mismatched_witness_is_rejected(monkeypatch, field, value):
    source, receipt = fixture(monkeypatch)
    before = json.dumps(source)
    receipt["changes"][0]["observations"][0][field] = value
    monkeypatch.setattr(audit, "HASH", sha256(audit.encoded(receipt)).hexdigest())
    with pytest.raises(ValueError):
        audit.reconcile(source, receipt)
    assert json.dumps(source) == before
