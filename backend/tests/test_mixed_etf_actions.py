"""Synthetic sessions exercising mixed portfolios without opening any market database."""

import json
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal as D
from random import Random
from types import SimpleNamespace

import pytest

from app.backtest.cash_dividend import ResearchCashDividend, ResearchCashDividendLedger
from scripts.research.mixed_etf_actions import Ledger

CASH, SPLIT, MERGE, OTHER = "512400.SH", "512480.SH", "512200.SH", "515220.SH"
STOCK = "600000.SH"
DAYS = tuple(date(2025, 3, 3)+timedelta(days=i) for i in (0, 1, 2, 3, 4, 7, 8, 9, 10))
D0, RECORD, EX, NEXT, PAY, P5, P6, P7, P8 = DAYS


@dataclass(frozen=True)
class Notice:
    symbol: str = CASH
    announced_date: date = D0
    record_date: date = RECORD
    ex_date: date = EX
    payment_date: date | None = PAY
    cash_per_share: D = D("0.015")
    split_ratio: D = D(1)
    kind: str = "cash_dividend"
    rounding: str = "exact"
    source_sha256: str = "source"
    plan_sha256: str = "plan"


DIV = Notice()
TWO = Notice(SPLIT, D0, RECORD, NEXT, None, D(), D(2), "split", "exact")
COMBINE = Notice(
    MERGE, D0, RECORD, EX, None, D(), D("0.35806260"), "merge", "ceiling",
)


def fund(*events, halted=()):
    symbols = (CASH, SPLIT, MERGE, OTHER)
    # The quote objects have no prices. Settlement is independent of OHLC and trading volume.
    return SimpleNamespace(
        days=DAYS, listings=dict.fromkeys(symbols, D0),
        bars={(s, d): object() for s in symbols for d in DAYS if (s, d) not in halted},
        suspended=frozenset(halted), events={(e.symbol, e.ex_date): e for e in events},
    )


def session(book, d, held):
    block = book.open(d, held)
    assert type(block) is frozenset
    paid = book.close(d, held)
    assert isinstance(paid, D) and isinstance(book.receivable, D)
    return block, paid


def test_shared_portfolio_carries_claim_once_and_only_edits_etf_shares():
    market = fund(DIV, TWO, COMBINE, halted={(SPLIT, EX)})
    book, held = Ledger(market), {STOCK: 133}
    assert not book.open(RECORD, held)
    held.update({SPLIT: 300, MERGE: 400, CASH: 100})
    assert book.close(RECORD, held) == book.receivable == 0
    assert book.summary()["recorded"] == 3 and not book.summary()["examples"]
    assert session(book, EX, held) == ({CASH, SPLIT, MERGE}, 0)
    assert held == {CASH: 100, MERGE: 144, STOCK: 133, SPLIT: 300}
    assert book.receivable == D("1.50") and book.summary()["unpaid"] == 1
    assert book.open(NEXT, held) == {SPLIT}
    assert held[SPLIT] == 600
    del held[CASH]
    held[STOCK] = 500
    assert book.close(NEXT, held) == 0 and book.receivable == D("1.50")
    assert session(book, PAY, held) == (set(), D("1.50"))
    assert book.receivable == 0 and held == {STOCK: 500, MERGE: 144, SPLIT: 600}
    summary = json.loads(json.dumps(book.summary()))
    assert summary["unpaid"] == summary["recorded"] == 0
    assert summary["cash_paid"] == "1.50" and summary["receivable"] == "0.00"
    assert summary["cash_events"] == summary["splits"] == summary["merges"] == 1
    item, = (e for e in summary["examples"] if e["symbol"] == MERGE)
    assert item["after"] == 144 and D(item["theoretical"]) == D("143.22504")
    summary["examples"][0]["symbol"] = "changed"
    assert book.summary()["examples"][0]["symbol"] != "changed"


def test_registration_after_sale_and_remaining_inventory_on_payment_date():
    first, second = Ledger(fund(DIV)), Ledger(fund(DIV))
    sold, earned = {}, {}
    for book, holdings in ((first, sold), (second, earned)):
        book.open(D0, holdings)
        holdings[CASH] = 300
        book.close(D0, holdings)
        book.open(RECORD, holdings)
    sold.clear()
    earned[CASH] = 200
    for book, holdings in ((first, sold), (second, earned)):
        assert book.close(RECORD, holdings) == 0
        assert session(book, EX, holdings) == ({CASH}, 0)
        session(book, NEXT, holdings)
        assert not book.open(PAY, holdings)
    assert first.receivable == 0 and second.receivable == 3
    earned.clear()
    sold[CASH] = 500
    assert first.close(PAY, sold) == 0 and second.close(PAY, earned) == 3
    assert first.receivable == second.receivable == 0
    assert session(second, P5, earned) == (set(), 0)


@pytest.mark.parametrize("start", [EX, NEXT, PAY, P5, P8])
def test_late_cash_start_has_no_retroactive_distributions_or_units(start):
    market = fund(DIV, TWO, COMBINE, halted={(SPLIT, EX)})
    book, held = Ledger(market), {STOCK: 100}
    for d in DAYS[DAYS.index(start):]:
        blocked = book.open(d, held)
        if d == EX:
            assert blocked == {SPLIT, MERGE, CASH}
        if d == NEXT:
            assert blocked == {SPLIT}
            held[CASH] = 100
        assert book.close(d, held) == book.receivable == 0
    assert book.summary()["examples"] == []
    assert not {MERGE, SPLIT}.intersection(held) and held[STOCK] == 100


def test_cash_rounding_and_multiple_payments_even_on_next_record_day():
    same_day = replace(DIV, symbol=OTHER, payment_date=EX)
    later = replace(DIV, symbol=OTHER, record_date=EX, ex_date=NEXT, cash_per_share=D(".08"))
    market = fund(DIV, same_day, later)
    book, held = Ledger(market), {}
    book.open(RECORD, held)
    held.update({CASH: 100, OTHER: 1})
    book.close(RECORD, held)
    assert book.open(EX, held) == {CASH, OTHER}
    assert book.receivable == D("1.52")
    assert book.close(EX, held) == D(".02") and book.receivable == D("1.50")
    assert session(book, NEXT, held) == ({OTHER}, 0)
    assert book.receivable == D("1.58") and book.summary()["unpaid"] == 2
    assert session(book, PAY, held) == (set(), D("1.58"))
    assert book.summary()["cash_paid"] == "1.60" and len(book.summary()["examples"]) == 2


def test_unpaid_amount_is_not_cash_or_an_extra_payment_at_truncated_end():
    book = Ledger(fund(replace(DIV, payment_date=DAYS[-1]+timedelta(days=1))))
    held = {}
    book.open(RECORD, held)
    held[CASH] = 400
    book.close(RECORD, held)
    for day in DAYS[2:]:
        assert session(book, day, held)[1] == 0
    assert book.receivable == D("6.00")
    assert book.summary()["unpaid"] == 1 and book.summary()["cash_paid"] == "0.00"


def test_three_then_two_times_only_and_no_synthetic_zero_holdings():
    change = replace(TWO, ex_date=EX, split_ratio=D(3))
    again = replace(TWO, record_date=NEXT, ex_date=PAY)
    book, held = Ledger(fund(change, again, DIV)), {}
    book.open(RECORD, held)
    held[SPLIT] = 100
    book.close(RECORD, held)
    assert session(book, EX, held) == ({CASH, SPLIT}, 0)
    assert held == {SPLIT: 300}
    session(book, NEXT, held)
    assert session(book, PAY, held) == ({SPLIT}, 0)
    assert held == {SPLIT: 600} and book.summary()["splits"] == 2


def test_calendar_and_fill_invariants_allow_retry_after_rejected_changes():
    book, held = Ledger(fund(TWO, halted={(SPLIT, EX)})), {SPLIT: 100}
    with pytest.raises(ValueError, match="flat"):
        book.open(RECORD, held)
    held.clear()
    with pytest.raises(ValueError, match="corresponding"):
        book.close(RECORD, held)
    book.open(RECORD, held)
    with pytest.raises(ValueError, match="still open"):
        book.open(RECORD, held)
    held[SPLIT] = 100
    book.close(RECORD, held)
    for d in (NEXT, RECORD):
        with pytest.raises(ValueError, match="skipped"):
            book.open(d, held)
    held[SPLIT] = 200
    with pytest.raises(ValueError, match="after registration"):
        book.open(EX, held)
    held[SPLIT] = 100
    for day, after in ((EX, 100), (NEXT, 200)):
        assert book.open(day, held) == {SPLIT}
        assert held[SPLIT] == after
        held.clear()
        with pytest.raises(ValueError, match="blocked"):
            book.close(day, held)
        held[SPLIT] = after
        book.close(day, held)
    with pytest.raises(ValueError, match="corresponding"):
        book.close(NEXT, held)


@pytest.mark.parametrize("bad", [-1, 1.0, True, D(1)])
def test_registration_rejects_invalid_quantities_without_affecting_stock(bad):
    book, held = Ledger(fund(DIV)), {}
    book.open(RECORD, held)
    held.update({CASH: bad, STOCK: 400})
    with pytest.raises(ValueError, match="invalid fund holding"):
        book.close(RECORD, held)
    assert held == {CASH: bad, STOCK: 400}
    held[CASH] = 100
    book.close(RECORD, held)
    session(book, EX, held)
    assert book.receivable == D("1.50")


def test_second_failed_conversion_does_not_partially_post_an_earlier_merge_or_cash():
    fractional = replace(TWO, ex_date=EX, split_ratio=D("1.5"))
    book, held = Ledger(fund(DIV, COMBINE, fractional)), {}
    book.open(RECORD, held)
    held.update({MERGE: 400, CASH: 100, SPLIT: 1})
    book.close(RECORD, held)
    before = dict(held)
    for _ in range(2):
        with pytest.raises(ValueError, match="fractional allocation"):
            book.open(EX, held)
        assert before == held and not book.receivable and not book.summary()["examples"]


@pytest.mark.parametrize("event", [
    replace(DIV, announced_date=EX), replace(DIV, ex_date=NEXT),
    replace(DIV, payment_date=RECORD), replace(DIV, cash_per_share=0.01),
    replace(DIV, cash_per_share=D("NaN")), replace(DIV, split_ratio=D(2)),
    replace(DIV, symbol=STOCK), replace(COMBINE, rounding="floor"),
    replace(COMBINE, source_sha256=""), replace(TWO, ex_date=EX, kind="other"),
    replace(TWO, ex_date=EX, split_ratio=D(".5")), TWO,
])
def test_reject_ambiguous_terms_or_gap_without_verified_suspension(event):
    with pytest.raises(ValueError):
        Ledger(fund(event))


def test_cash_flows_match_standalone_research_dividends_for_varied_start_days():
    terms = (
        DIV, replace(DIV, symbol=OTHER, payment_date=EX),
        replace(DIV, record_date=NEXT, ex_date=PAY, payment_date=P6, cash_per_share=D(".045")),
        replace(DIV, symbol=OTHER, record_date=P5, ex_date=P6, payment_date=P7,
                cash_per_share=D(".35")),
    )
    market = fund(*terms)
    rng = Random(6287)
    for _ in range(600):
        sessions = DAYS[rng.randrange(7):]
        book, held = Ledger(market), {STOCK: 200}
        reference = ResearchCashDividendLedger([
            ResearchCashDividend(
                e.symbol, e.record_date, e.ex_date, e.payment_date, e.cash_per_share,
            ) for e in terms if e.record_date >= sessions[0]
        ], tax_rate=D(), calendars={CASH: sessions, OTHER: sessions})
        received = D()
        for day in sessions:
            reference.accrue_at_open(day)
            banned = book.open(day, held)
            assert book.receivable == reference.receivable
            for s in (CASH, OTHER):
                if s not in banned:
                    held[s] = rng.randrange(4000) if rng.randrange(10) > 1 else 0
            expected = reference.settle_at_close(day, held)
            assert book.close(day, held) == expected
            assert held[STOCK] == 200 and book.receivable == reference.receivable
            received += expected
        assert D(book.summary()["cash_paid"]) == received


def test_markets_must_separate_missing_prices_suspensions_and_registration():
    m = fund(DIV)
    del m.bars[CASH, EX]
    with pytest.raises(ValueError, match="session"):
        Ledger(m)
    m = fund(DIV)
    m.suspended = frozenset({(CASH, NEXT)})
    with pytest.raises(ValueError, match="suspension"):
        Ledger(m)
    m = fund(DIV)
    m.events[STOCK, EX] = DIV
    with pytest.raises(ValueError, match="miskeyed"):
        Ledger(m)
    m = fund()
    m.listings[STOCK] = D0
    with pytest.raises(ValueError, match="fund market"):
        Ledger(m)
