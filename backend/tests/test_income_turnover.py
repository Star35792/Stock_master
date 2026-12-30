"""Synthetic per-stock reconciliation across actual order, action and FIFO paths."""

from decimal import Decimal as D

import pytest

from app.backtest.stock_scenario import ExDateEvent
from scripts.research import income_turnover as turnover
from tests import test_mixed_stock_actions as actions
from tests.test_income_risk import SYMBOLS, S, _launch, _step


def _account(*, observer=True, multi=False, count=24, empty=False, **kwargs):
    book, batch, days = _launch(count=count, **kwargs)
    if observer:
        book.stocks = turnover.Ledger(supplemental=book.setup.supplemental)
    picks = () if empty else (S,)
    if multi:
        picks = SYMBOLS[:2]
        batch.inputs.events[days[4]] = {
            S: ExDateEvent(D(".10001"), D(".2"), "mixed", share_components_checked=True),
            SYMBOLS[1]: ExDateEvent(D(".15"), D(), "cash_dividend"),
        }
        # Two FIFO lots share the second dividend. Their individual tax rounds to
        # 10.00 and 0.00, while the security's single daily debit rounds to 10.01.
        batch.inputs.events[days[7]] = {S: ExDateEvent(D(".000035"), D(), "cash_dividend")}
        batch.inputs.quotes[S, days[22]].open = D("10.50")
    if count == 45:
        batch.inputs.events[days[31]] = {S: ExDateEvent(D(".3"), D(), "cash_dividend")}
    for i, day in enumerate(days):
        if multi and i == 22:
            picks = ()
        sigma = ".01" if i == 0 else ".02" if i <= 22 else ".04"
        _step(book, batch, day, picks=picks, sigma=sigma)
    return book, book.outcome(days)


@pytest.mark.parametrize("supplemental", [False, True])
@pytest.mark.parametrize("stress", [False, True])
def test_credits_sale_tax_and_unsold_rights_are_symbol_specific(supplemental, stress):
    setup = dict(multi=True, supplemental=supplemental, stress=stress)
    book, row = _account(**setup)
    _, original = _account(observer=False, **setup)
    result = turnover.by_symbol(book, row)
    assert result == turnover.by_symbol(book, row)
    assert row == original and book.stocks.tax.days == ()
    sold, retained = result[S], result[SYMBOLS[1]]
    assert (sold["fills"], sold["shares"]) == (2, 0)
    assert (sold["bought"], sold["grants"], sold["sold"]) == (500, 100, 600)
    assert sold["price_pnl"] == 600 * D("10.50") - 500 * D(10)
    assert sold["dividend"] == D("50.03")
    assert sold["tax"] == row["tax"] == D("10.01")
    assert sold["friction"] == sum(t[6] for t in book.fills if t[2] == S)
    assert sold["net"] == D("1340.02") - sold["friction"]
    assert (retained["fills"], retained["shares"]) == (1, 500)
    assert retained["tax"] == 0 and row["pending_tax"] == D(15)
    assert retained["dividend"] == D(75)
    assert retained["net"] == D(75) - retained["friction"]
    assert sold["net"] + retained["net"] == row["stock_pnl"] == row["final"] - D(50000)


@pytest.mark.parametrize(
    "count,fills,shares,dividend,tax",
    [(22, 1, 500, 50, 0), (24, 3, 500, 50, 10), (45, 4, 0, 200, 40)],
)
def test_pending_orders_and_repeated_entries_do_not_reuse_old_dividend_rights(
    count,
    fills,
    shares,
    dividend,
    tax,
):
    book, row = _account(count=count)
    item = turnover.by_symbol(book, row)[S]
    assert item["fills"] == fills and item["shares"] == shares
    assert item["dividend"] == dividend and item["tax"] == tax
    assert item["price_pnl"] == 0
    assert item["net"] == dividend - tax - row["friction"]


def test_empty_account_has_no_contribution():
    book, row = _account(empty=True)
    assert turnover.by_symbol(book, row) == {}


@pytest.mark.parametrize("count", [23, 24])
def test_rejected_exit_is_still_marked_and_untaxed_until_filled_without_trace(count):
    book, batch, days = _launch(count=count)
    book.stocks = turnover.Ledger()
    book.detail = None
    batch.inputs.quotes[S, days[22]].open = D(9)
    batch.inputs.quotes[S, days[22]].close = D("9.40")
    if count == 24:
        batch.policy.bands[S, days[23]] = ("test", D("10.34"), D("8.46"))
        batch.inputs.quotes[S, days[23]].high = D("10.34")
    for i, day in enumerate(days):
        _step(book, batch, day, sigma=".02" if i in (1, 21) else ".01")
    row = book.outcome(days)
    assert "trace" not in row and row["audit"]["exit_orders"] == 2
    item = turnover.by_symbol(book, row)[S]
    if count == 23:
        assert item["shares"] == 500 and item["fills"] == 1
        assert item["tax"] == 0 and item["price_pnl"] == -300
    else:
        assert item["shares"] == 0 and item["fills"] == 2
        assert item["tax"] == 10 and item["price_pnl"] == 0


def test_deferred_cash_is_counted_once_after_release_and_fifo_sale():
    ledger, holdings = turnover.Ledger(supplemental=True), {}
    a, b, c, e, f, s = actions.A, actions.B, actions.C, actions.E, actions.F, actions.S
    inputs = actions.market({c: {s: actions.UNKNOWN}}, halted={(s, c)})
    facts = actions.deferred("defer_floor", None).book.facts
    actions.settle(ledger, holdings, a, inputs, facts)
    actions.settle(ledger, holdings, b, inputs, facts, buys={s: 500})
    actions.settle(ledger, holdings, c, inputs, facts)
    actions.settle(ledger, holdings, e, inputs, facts)
    actions.settle(ledger, holdings, f, inputs, facts, sells={s: 500})
    report, flow = ledger.summary(), ledger.flows[s]
    assert report["deferred"] == 1
    assert flow.dividend == report["cash_paid"] == D("56.50")
    assert flow.tax == report["tax_debited"] == D("11.30")


@pytest.mark.parametrize(
    "field", ["trades", "stock_gross", "tax", "friction", "stock_pnl", "final", "fund_pnl"]
)
def test_mismatched_outcome_rejected(field):
    book, row = _account()
    with pytest.raises(ValueError):
        turnover.by_symbol(book, {**row, field: row[field] + D(".01")})


def test_incomplete_or_uninstrumented_book_cannot_silently_lose_realized_tax():
    book, row = _account(observer=False)
    with pytest.raises(ValueError, match="complete instrumented"):
        turnover.by_symbol(book, row)
    book, row = _account()
    with pytest.raises(ValueError, match="complete instrumented"):
        turnover.by_symbol(book, {"blocked": "unsettled"})
    with pytest.raises(ValueError, match="journal"):
        turnover.by_symbol(book, dict(row, stock_actions="changed"))
    book.stocks.flows[S].grants += 1
    with pytest.raises(ValueError, match="full entries"):
        turnover.by_symbol(book, row)
    book.fills.pop()
    with pytest.raises(ValueError, match="journal"):
        turnover.by_symbol(book, row)
