"""Synthetic ledger examples. No account database, market release or broker required."""

from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal as D
from random import Random

import pytest

from app.backtest.cash_dividend_tax import CashDividendTaxLedger, holding_rate
from app.backtest.stock_scenario import ExDateEvent, StockReplayScenario

A, B = "600000.SH", "000001.SZ"
START = date(2024, 1, 2)
NEXT = date(2024, 1, 3)


@pytest.mark.parametrize(("bought", "sold", "expected"), [
    ("2023-01-08", "2023-02-08", "0.20"),
    ("2023-01-08", "2023-02-09", "0.10"),
    ("2023-01-08", "2024-01-08", "0.10"),
    ("2023-01-08", "2024-01-09", "0"),
    ("2023-01-31", "2023-02-28", "0.20"),
    ("2023-01-31", "2023-03-01", "0.10"),
    ("2024-01-31", "2024-02-29", "0.20"),
    ("2024-01-31", "2024-03-01", "0.10"),
    ("2024-02-29", "2025-02-28", "0.10"),
    ("2024-02-29", "2025-03-01", "0"),
    ("2023-12-31", "2024-01-31", "0.20"),
    ("2024-07-31", "2024-09-02", "0.10"),
])
def test_natural_anniversaries_include_boundary_sale(bought, sold, expected):
    assert holding_rate(date.fromisoformat(bought), date.fromisoformat(sold)) == D(expected)


def test_regulator_fifo_case_assesses_tax_before_next_open_without_booking_cash_again():
    # Shenzhen CSRC investor education example, with a research ex-date of July 16.
    book = CashDividendTaxLedger()
    for day, q in [("2024-05-22", 10000), ("2024-05-27", 5000), ("2024-06-19", 5000)]:
        book.close(date.fromisoformat(day), buys={A: q})
    first = book.close(date(2024, 6, 24), sells={A: 15000})
    assert [line.lot.quantity for line in first.lines] == [10000, 5000]
    assert first.tax == first.gross == 0
    record = date(2024, 7, 15)
    book.close(record)
    ex = book.close(
        date(2024, 7, 16), sells={A: 5000}, dividends={A: D("2")}, record_dates={A: record},
    )
    assert ex.gross == 10000 and ex.tax == 2000
    assert ex.lines[0].lot.acquired == date(2024, 6, 19)
    assert ex.lines[0].rate == D(".2")
    assert not ex.lines[0].lot.rights[0].proxy
    assert book.close(date(2024, 7, 17)).tax == 0
    assert not book.positions
    assert book.summary()["tax"] == 2000


def test_old_new_and_partial_lots_with_repeated_cash_and_all_three_brackets():
    book = CashDividendTaxLedger()
    for d in [date(2022, 1, 10), date(2023, 11, 10), START]:
        book.close(d, buys={A: 100})
    first = book.close(NEXT, dividends={A: D("1")})
    assert first.gross == 300 and first.tax == 0
    assert first.movements[0].right.proxy and first.movements[0].right.record_date == START
    sold = book.close(date(2024, 1, 4), sells={A: 240})
    assert sold.tax == 18
    assert [(x.lot.quantity, x.basis, x.tax) for x in sold.lines] == [
        (100, 100, 0), (100, 100, 10), (40, 40, 8),
    ]
    assert book.summary()["pending_tax"] == 12
    assert book.positions == {A: 60}
    second = book.close(date(2024, 1, 5), dividends={A: D(".50")}, buys={A: 100})
    assert second.gross == 30
    assert [x.per_share for x in book.lots[A]] == [D("1.50"), D(0)]
    final = book.close(date(2024, 2, 5), sells={A: 160})
    assert final.tax == 9
    assert [len(x.lot.rights) for x in final.lines] == [2, 0]
    summary = book.summary()
    assert summary["by_rate"] == {
        "0": dict(basis=100, tax=0), "10": dict(basis=190, tax=19),
        "20": dict(basis=40, tax=8),
    }
    assert summary["tax"] == 27 and summary["gross"] == summary["sold_basis"] == 330
    assert summary["pending_tax"] == summary["remaining_basis"] == 0
    assert summary["dividends"] == summary["proxy_dividends"] == 2


def test_same_day_net_change_and_new_shares_have_no_previous_rights():
    book = CashDividendTaxLedger()
    book.close(START, buys={A: 500})
    book.close(NEXT, dividends={A: D(1)}, buys={A: 200}, sells={A: 200})
    assert book.positions == {A: 500}
    assert len(book.lots[A]) == 1 and book.lots[A][0].acquired == START
    assert book.days[-1].tax == 0
    added = book.close(date(2024, 1, 4), buys={A: 200}, sells={A: 100})
    assert not added.lines and book.lots[A][-1].per_share == 0
    reduction = book.close(date(2024, 1, 5), buys={A: 100}, sells={A: 400})
    assert reduction.tax == 60 and reduction.lines[0].lot.quantity == 300
    credit = book.close(date(2024, 1, 8), dividends={A: D(".1")}, credits={A: 90})
    assert credit.gross == 30 and credit.movements[0].closing == 390
    assert [lot.per_share for lot in book.lots[A]] == [D("1.1"), D(".1"), 0]
    book.close(date(2024, 1, 9), dividends={A: D(".2")})
    sold = book.close(date(2024, 1, 10), sells={A: 390})
    assert sold.lines[-1].lot.acquired == date(2024, 1, 8)
    assert sold.lines[-1].basis == 18 and sold.lines[-1].tax == D("3.60")
    assert book.summary()["credit_events"] == 1 and book.summary()["credit_shares"] == 90


def test_cents_round_once_per_stock_per_day_and_pending_is_incremental():
    book = CashDividendTaxLedger()
    book.close(START, buys={A: 100, B: 100})
    book.close(NEXT, buys={A: 100})
    day = book.close(
        date(2024, 1, 4), dividends={A: D(".00015"), B: D(".00015")},
        sells={A: 200, B: 100},
    )
    assert day.gross == D(".05") and day.tax == D(".01")
    assert [line.tax for line in day.lines] == [0, 0, D(".01")]  # B then A by code
    assert book.summary()["basis"] == D(".045")
    book.close(date(2024, 1, 5), buys={A: 200})
    partial = book.close(date(2024, 1, 8), dividends={A: D(".00025")}, sells={A: 100})
    assert partial.tax == D(".01")
    assert book.summary()["pending_tax"] == 0  # same-day all-sale total would still be .01
    book.close(date(2024, 1, 9))
    assert book.summary()["pending_tax"] == D(".01")
    assert book.summary()["tax"] == D(".02")


def test_no_prior_position_no_right_and_known_record_must_match_previous_close():
    book = CashDividendTaxLedger()
    close = book.close(START, buys={A: 100}, dividends={A: D("4")})
    assert close.gross == 0 and book.lots[A][0].per_share == 0
    book.close(NEXT)
    ex = date(2024, 1, 4)
    for records in ({A: START}, {A: ex}, {A: datetime(2024, 1, 3)}, {B: NEXT}):
        with pytest.raises(ValueError, match="record date"):
            book.close(ex, dividends={A: D(1)}, record_dates=records)
    assert book.summary()["days"] == 2
    book.close(ex, dividends={A: D(1)}, record_dates={A: NEXT})
    assert book.summary()["proxy_dividends"] == 0
    assert book.summary()["pending_tax"] == 20
    book.close(date(2024, 2, 5))
    assert book.summary()["pending_tax"] == 10
    book.close(date(2025, 1, 3))
    assert book.summary()["pending_tax"] == 0 and book.summary()["remaining_basis"] == 100
    assert book.summary()["tax"] == 0 and book.positions == {A: 100}


def test_legacy_flat_tax_and_gross_settlement_are_alternatives():
    book = CashDividendTaxLedger()
    book.close(START, buys={A: 100})
    events = {NEXT: {A: ExDateEvent(D(".80"), D(".10"), "mixed")}}
    gross = StockReplayScenario(events, {}, D()).apply_at_open(NEXT, {A: 100}, {A})
    flat = StockReplayScenario(events, {}, D(".20")).apply_at_open(NEXT, {A: 100}, {A})
    actual = book.close(NEXT, dividends={A: D(".80")}, credits={A: 10})
    assert actual.gross == gross == 80 and actual.tax == 0 and flat == 64
    sold = book.close(date(2024, 2, 5), sells={A: 110})
    assert gross - sold.tax == 72 and sold.tax == 8


@pytest.mark.parametrize("symbol", [
    "510300.SH", "159915.SZ", "688001.SH", "300001.SZ", "920001.BJ", "600000.sh",
    "600000", "001001.SZ", 600000, None,
])
def test_reject_non_main_board_and_noncanonical_symbols(symbol):
    with pytest.raises(ValueError, match="stock"):
        CashDividendTaxLedger().close(START, buys={symbol: 100})


@pytest.mark.parametrize("invalid", [
    dict(buys={A: True}), dict(buys={A: -1}), dict(sells={A: D(100)}),
    dict(credits={A: 0}), dict(buys=[(A, 100)]), dict(dividends={A: 1.0}),
    dict(dividends={A: D(0)}), dict(dividends={A: D("-1")}), dict(dividends={A: D("NaN")}),
    dict(dividends={A: D("Infinity")}), dict(sells={A: 200}, buys={A: 300}),
    dict(credits={B: 100}),
])
def test_invalid_batch_cannot_advance_day_or_mutate_inventory(invalid):
    book = CashDividendTaxLedger()
    book.close(START, buys={A: 100})
    before = book.summary(), book.lots, book.days
    with pytest.raises(ValueError):
        book.close(NEXT, **invalid)
    assert (book.summary(), book.lots, book.days) == before


def test_invalid_later_symbol_rejects_entire_day_and_public_views_are_snapshots():
    book = CashDividendTaxLedger()
    book.close(START, buys={A: 100, B: 100})
    with pytest.raises(ValueError, match="uncovered"):
        book.close(NEXT, dividends={B: D("1")}, sells={B: 100, A: 101})
    assert book.positions == {A: 100, B: 100} and book.summary()["gross"] == 0
    assert not book.lots[B][0].rights
    book.close(NEXT, dividends={B: D("1")}, sells={B: 100, A: 100})
    book.summary()["by_rate"]["20"]["tax"] = D(0)
    book.lots.clear()
    assert book.summary()["tax"] == 20
    for invalid in (START, NEXT, None, datetime(2024, 1, 5)):
        with pytest.raises(ValueError, match="close"):
            book.close(invalid)
    with pytest.raises(ValueError, match="boolean"):
        CashDividendTaxLedger(retain_days=1)
    with pytest.raises(ValueError, match="regime"):
        old = CashDividendTaxLedger()
        old.close(date(2015, 9, 7), buys={A: 100})
        old.close(date(2015, 9, 8), dividends={A: D(".1")})


def test_streaming_and_full_ledgers_match_independent_individual_share_replay():
    full = CashDividendTaxLedger()
    stream = CashDividendTaxLedger(retain_days=False)
    shares = {A: [], B: []}
    random = Random(20261228)
    paid = D()
    for offset in range(500):
        day = START + timedelta(days=offset)
        buys, sells, dividends, credits = {}, {}, {}, {}
        expected = D()
        for symbol, held in shares.items():
            bought = random.randrange(5)
            sold = random.randint(0, min(len(held), 4))
            credit = int(bool(held) and offset % 27 == 0)
            if bought:
                buys[symbol] = bought
            if sold:
                sells[symbol] = sold
            if credit:
                credits[symbol] = credit
            if offset % 11 == 0:
                dividends[symbol] = D(random.randrange(1, 300)) / 10000
                for share in held:
                    share[1] += dividends[symbol]
            charge = D()
            for _ in range(sold - bought - credit):
                acquired, basis = held.pop(0)
                months = (day.year - acquired.year) * 12 + day.month - acquired.month
                if day.day > acquired.day:
                    months += 1
                charge += basis * (D(".20") if months <= 1 else D(".10") if months <= 12 else 0)
            expected += charge.quantize(D(".01"), rounding=ROUND_HALF_UP)
            held.extend([day, D()] for _ in range(bought + credit - sold))
        inputs = dict(buys=buys, sells=sells, credits=credits, dividends=dividends)
        result = full.close(day, **inputs)
        assert stream.close(day, **inputs) == result
        assert result.tax == expected
        paid += expected
        assert stream.positions == {s: len(q) for s, q in shares.items() if q}
        assert stream.summary() == full.summary()
        assert full.summary()["tax"] == paid
        assert stream.summary()["remaining_basis"] == sum(
            amount for items in shares.values() for _, amount in items
        )
    assert not stream.days and len(full.days) == 500
