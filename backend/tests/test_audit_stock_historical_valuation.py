from datetime import date, datetime, timedelta
from decimal import Decimal as D

import pytest

from scripts.research import audit_stock_historical_valuation as audit


def _filing(**fields):
    return {"unit": "CNY", **fields}


def test_reprice_uses_ordinary_bank_profit_and_does_not_raise_the_technical_limit():
    pieces = [
        _filing(ordinary_profit="34072000000"),
        _filing(ordinary_profit="66784000000"),
        _filing(ordinary_profit="35196000000", prior_ordinary_profit="34072000000",
                ordinary_equity="746802000000"),
        _filing(ordinary_profit="35196000000", issued_shares="55645162264"),
    ]
    value = audit.issuer_reprice("601998.SH", D("9.05"), D("8.95"), pieces)
    assert value["ttm_common_profit"] == D("67908000000")
    assert value["pe_15_cap"] == D("18.30")
    assert value["pb_1_5_cap"] == D("20.13")
    assert (value["limit"], value["first_day"]) == (D("8.95"), 1)

    pieces[-1]["ordinary_profit"] = "37602000000"
    with pytest.raises(ValueError, match="ordinary profit differ"):
        audit.issuer_reprice("601998.SH", D("9.05"), D("8.95"), pieces)


def test_reprice_reconciles_cancellation_and_blocks_an_unreachable_book_cap():
    pieces = [
        _filing(ordinary_profit="2407640000"),
        _filing(ordinary_profit="4681320000"),
        _filing(ordinary_profit="2087740000", prior_ordinary_profit="2407640000",
                ordinary_equity="23448330000", issued_shares="3095785107"),
        _filing(retired_shares="600000", issued_shares="3095185107"),
    ]
    value = audit.issuer_reprice("600803.SH", D("18.58"), D("18.39"), pieces)
    assert (value["ttm_common_profit"], value["limit"]) == (D("4361420000"), D("11.36"))
    assert (value["first_day"], value["day_three_floor"]) == (None, D("13.55"))

    pieces[-1]["issued_shares"] = "3095785107"
    with pytest.raises(ValueError, match="does not reconcile"):
        audit.issuer_reprice("600803.SH", D("18.58"), D("18.39"), pieces)


def test_reprice_excludes_loss_even_with_positive_book_and_reachable_technical_price():
    pieces = [
        _filing(ordinary_profit="1676574.82"),
        _filing(ordinary_profit="-7985557.67"),
        _filing(ordinary_profit="-58386550.37", prior_ordinary_profit="1676574.82",
                ordinary_equity="1919649418.72", issued_shares="645962414"),
    ]
    value = audit.issuer_reprice("605008.SH", D("14.25"), D("14.10"), pieces)
    assert value["ttm_common_profit"] == D("-68048682.86")
    assert value["pb_1_5_cap"] == D("4.45")
    assert all(value[key] is None for key in ("pe_15_cap", "limit", "first_day", "day_three_floor"))


def test_filing_clock_distinguishes_public_disclosure_and_local_availability(monkeypatch):
    symbol = "601298.SH"
    signal = date(2026, 9, 23)
    late = datetime.fromisoformat("2026-11-28T14:55:00+08:00")
    periods = dict(zip(audit.RECEIPTS[symbol], audit.PERIODS, strict=True))

    def receipt(_, snapshot_id, *, dataset, source, as_of):
        assert (dataset, source) == (audit.DATASET, audit.SOURCE)
        if late >= as_of:
            return None
        period = periods[snapshot_id]
        disclosed = signal if snapshot_id in future_documents else period + timedelta(days=45)
        return ({"symbol": symbol, "period_or_event": str(period),
                 "public_disclosure_date": str(disclosed), "manual_transcription": _filing()},
                late, late)

    future_documents = set()
    monkeypatch.setattr(audit, "_receipt", receipt)
    assert audit._filings(None, symbol, signal, late) == ([], None)
    now = late + timedelta(minutes=1)
    assert audit._filings(None, symbol, signal, now) == ([_filing()] * 3, late)
    future_documents.add(audit.RECEIPTS[symbol][-1])
    with pytest.raises(ValueError, match="invalid identity or clock"):
        audit._filings(None, symbol, signal, now)
