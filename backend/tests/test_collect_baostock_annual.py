from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as Row

import pytest

from scripts.ingest import collect_baostock_annual as archive

S = "600019.SH"
KEY = (S, 2023, "profit")


def _get(values=None, *, status="0"):
    def query(code, year, quarter):
        assert code == "sh.600019" and year == 2023 and quarter == 4
        return Row(
            error_code=status, fields=list(archive.vendor.FIELDS["profit"]),
            data=[] if values is None else [values],
        )
    return archive._get(Row(query_profit_data=query), *KEY)


def test_issuer_queries_have_unique_typed_receipts_even_if_empty():
    c = _get()
    assert c.count == 0 and not c.error
    rows, todo, proof = archive.review([KEY[:2]], {31: c})
    assert rows == {KEY: (31, None)}
    assert {k for _, _, k in todo} == {"balance", "cash"}
    assert proof["empty"] == 1 and proof["accepted"] == 1
    with pytest.raises(ValueError, match="conflicting"):
        archive.review([KEY[:2]], {31: c, 33: c})
    with pytest.raises(ValueError, match="conflicting"):
        archive.review([KEY[:2]], {31: replace(c, count=1)})
    with pytest.raises(ValueError, match="unknown"):
        archive.review([("600007.SH", 2023)], {31: c})


def test_response_is_not_certified_when_rejected_or_wrong_security():
    failure = _get(status="9")
    assert failure.error == "api_rejection" and not failure.raw
    rejected = _get(["sh.600020", "2024-03-31", "2023-12-31"] + ["0"]*8)
    assert rejected.error == "rejected_data" and "sh.600020" in rejected.raw
    rows, pending, proof = archive.review([KEY[:2]], {61: failure, 62: rejected})
    assert not rows and len(pending) == 3
    assert proof["errors"] == {"api_rejection": 1, "rejected_data": 1}


def test_publication_after_receipt_is_quarantined_not_retried_or_mistaken_for_empty():
    cap = _get(["sh.600019", "2024-04-25", "2023-12-31"] + ["0"]*8)
    midnight = datetime(2024, 4, 24, 16, tzinfo=UTC)
    early = replace(cap, observed=midnight - timedelta(microseconds=1))
    rows, pending, proof = archive.review([KEY[:2]], {101: early})
    assert rows == {} and KEY not in pending
    assert proof["quarantined"] == 1 and proof["accepted"] == proof["empty"] == 0
    assert proof["accepted"] + proof["pending"] + proof["quarantined"] == proof["expected"]
    assert proof["values"] == proof["errors"] == {}
    assert proof["quarantine_examples"] == [dict(
        symbol=S, year=2023, kind="profit", batch=101, reason="publication_after_receipt",
        pub_date="2024-04-25", received="2024-04-24", observed_at=early.observed.isoformat(),
        response_sha256=early.packet()["response_sha256"],
    )]
    assert archive.review([KEY[:2]], {101: early}) == (rows, pending, proof)
    on_time = replace(cap, observed=midnight)
    good, _, details = archive.review([KEY[:2]], {102: on_time})
    assert details["quarantined"] == 0 and details["values"] == {"profit": 1}
    assert good[KEY][1].pub_date.isoformat() == "2024-04-25"
    for history in ({101: early, 102: on_time}, {102: on_time, 101: early}):
        with pytest.raises(ValueError, match="conflicting"):
            archive.review([KEY[:2]], history)


def test_complete_but_quarantined_key_does_not_reopen_sdk(monkeypatch):
    cap = _get(["sh.600019", "2024-04-25", "2023-12-31"] + ["0"]*8)
    records = {11: replace(cap, observed=datetime(2024, 4, 24, 15, tzinfo=UTC))}
    for i, kind in enumerate(("balance", "cash"), 12):
        result = Row(error_code="0", fields=list(archive.vendor.FIELDS[kind]), data=[])
        sdk = Row(**{archive.KINDS[kind]: lambda r=result, **_: r})
        records[i] = archive._get(sdk, S, 2023, kind)
    monkeypatch.setattr(archive, "plan", lambda _: ((S,), (KEY[:2],), {}))
    monkeypatch.setattr(archive.missing, "_read", lambda f: f())
    monkeypatch.setattr(archive.store, "read", lambda _: ((S,), records))
    monkeypatch.setattr(archive, "_collect", lambda *_: pytest.fail("reopened SDK"))
    rows, proof = archive.load("synthetic", collect=True)
    assert KEY not in rows and proof["pending"] == 0 and proof["quarantined"] == 1
    assert proof["accepted"] == proof["empty"] == 2
