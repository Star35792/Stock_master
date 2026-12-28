from decimal import Decimal as D
from types import SimpleNamespace as Row

import duckdb
import pytest

from app.backtest.stock_scenario import ExDateEvent
from scripts.research import (
    challenge_main_board_execution as study,
    small_stock_close_orders as locked,
)
from tests.test_main_board_account import A, B, C, E, S, simulated

CASH = ExDateEvent(D("0.20"), D(), "cash_dividend")


def try_book(*, name="retry", rights=None, weights=None, **kwargs):
    def factory(mode, cat):
        account = study.paired.Account(mode, cat)
        account.book = study.Book(cat, account.book.costs)
        account.book.attach(
            name, {A: [(S, 1)], B: [(S, 1)]},
            {(S, B): D("0.20")} if rights is None else rights,
        )
        return account
    return simulated(weights or {A: {S: study.UNIT}}, factory=factory, **kwargs)


def test_price_ranking_keeps_every_active_affordable_target_and_never_forces_exposure():
    entries = [(s, val) for s, val in zip("zyxabcd", (1, 1, 1, 0, 1, 1, 1), strict=True)]
    prices = dict(z=D(100), y=D("62.5"), x=D("62.51"), b=D(23), c=D(10), d=D(1))
    weights = dict.fromkeys("xyz", study.UNIT)
    result, swaps, count = study.substitute(entries, weights, prices, D(50000))
    assert swaps == {"z": "b", "x": "c"}
    assert count == 2 and result == dict.fromkeys("byc", study.UNIT)
    assert study.substitute(entries, {}, prices, D(50000)) == ({}, {}, 0)
    original = {s: prices[s] for s in weights}
    assert study.substitute(entries, weights, original, D(50000)) == (weights, {}, 2)
    with pytest.raises(ValueError, match="substitution"):
        study.substitute(entries, {"a": study.UNIT}, prices, D(50000))


@pytest.mark.parametrize("field,val", [
    ("cash_dividend", 0), ("action_type", "mixed"), ("rights_issue_price", D(1)),
    ("rights_issue_ratio", D(".1")), ("bonus_share_ratio", D(".2")), ("source_name", " "),
    ("transfer_share_ratio", D(".3")), ("split_ratio", D(2)), ("id", None),
])
def test_cash_proof_excludes_incomplete_or_combined_distributions(field, val):
    value = dict(action_type="cash_dividend", id=10, source_name="source", cash_dividend=D(".2"),
                 rights_issue_price=D(), rights_issue_ratio=D(), transfer_share_ratio=None,
                 bonus_share_ratio=None, split_ratio=None)
    assert study.pure_cash([value]) == D(".2")
    assert study.pure_cash([]) is study.pure_cash([value, value]) is None
    assert study.pure_cash([value | {field: val}]) is None


def test_date_and_symbol_binding_of_cash_actions():
    with duckdb.connect() as con:
        con.execute("""
            CREATE TABLE actions AS
            SELECT ? AS symbol,? AS ex_date,'cash_dividend' action_type,0.20 cash_dividend,
                0 bonus_share_ratio,0 transfer_share_ratio,0 rights_issue_ratio,
                0 rights_issue_price, NULL split_ratio,'fixture' source_name,1 id
        """, [S, B])
        assert study.dividends(con, [B], {B: {S: CASH}})[0] == {(S, B): D(".20")}
        assert not study.dividends(con, [B], {A: {S: CASH}})[0]
        con.execute("INSERT INTO actions SELECT * FROM actions")
        assert not study.dividends(con, [B], {B: {S: CASH}})[0]


@pytest.mark.parametrize("split", [None, 1, 2, 3])
def test_new_order_only_after_cash_veto_and_rechecked_close_across_segments(split):
    state, row = try_book(events={B: {S: CASH}}, split=split)
    assert "total" in row
    book = state.book
    assert book.stats["retry_requested"] == book.stats["retry_ordered"] == 1
    assert book.stats["retry_filled"] == 1
    assert [(t.signal_date, t.trade_date, t.quantity) for t in book.trades] == [(B, C, 600)]
    assert [o.decision for o in book.orders] == [A, B]
    assert book.orders[-1].quantity <= book.orders[0].quantity
    assert not book.deferred_buys and not book.recheck


@pytest.mark.parametrize("change", ["absent", "amount", "st", "new", "original", "repeat"])
def test_no_retry_at_status_conflict_unsupported_event_or_new_signal(change):
    params = dict(events={B: {S: CASH}})
    if change == "absent":
        params.update(rights={})
    if change == "amount":
        params.update(rights={(S, B): D(".3")})
    if change == "st":
        params.update(statuses={B: "st"})
    if change == "new":
        params.update(weights={A: {S: study.UNIT}, B: {}})
    if change == "original":
        params.update(name="trend")
    if change == "repeat":
        params.update(
            events={B: {S: CASH}, C: {S: CASH}}, rights={(S, B): D(".2"), (S, C): D(".2")},
        )
    state, record = try_book(**params)
    assert record["blocked"] == "no fills"
    assert len(state.book.orders) == (2 if change == "repeat" else 1)


def test_cancel_if_share_change_and_cap_at_new_budget_or_previous_increment():
    state, _ = try_book()
    b = state.book
    b.positions[S] = 300
    b.policy = Row(status={(S, E): "normal"})
    inputs = Row(
        quotes={(S, E): Row(close=D(10), is_suspended=False)}, marks={}, suspended_days=set(),
        events={E: {S: CASH}},
    )
    b.receipts = {(S, E): D(".2")}
    for held, q, expected in [(200, 200, {}), (300, 100, {S: 400}), (300, 600, {S: 600})]:
        order = locked.Instruction(C, S, held, held+q, q, D(11), D(11)*q+D(10))
        b.recheck[S] = (E, order)
        assert b.follow_up_buys(E, inputs) == expected
        assert not b.recheck


def test_secondary_requests_share_one_frozen_batch_and_cannot_replace_a_pending_sale():
    other = "600002.SH"
    book = locked.Book(study.small.Costs("base"), None)
    book.deferred_buys[other] = 300
    observed = []
    book.freeze = lambda d, p, q, second: observed.append((d, q, second))
    book.next_close(B, Row(events={B: {S: CASH}}), extra={S: 600})
    assert observed == [(B, {other: 300, S: 600}, True)]
    book.retry_sells[S] = 0
    with pytest.raises(ValueError, match="duplicate"):
        book.next_close(B, Row(events={}), extra={S: 600})


def test_two_retry_buys_share_actual_cash_without_anticipating_sales():
    other = "600002.SH"
    held = [f"60002{i}.SH" for i in range(5)]
    universe = Row(admits=lambda *_: True, can_add=lambda s, d, status: status == "normal")
    state = study.paired.Account("base", universe)
    book = study.Book(universe, state.book.costs)
    book.attach("retry", {}, {(s, B): D(".2") for s in (S, other)})
    book.cash = D(8500)
    book.positions.update(dict.fromkeys(held, 100))
    book.prices.update(dict.fromkeys(held, D(83)))
    book.daily.append(Row(trade_date=B, total_equity=D(50000)))
    book.policy = Row(status={(s, B): "normal" for s in (S, other)})
    inputs = Row(
        quotes={(s, B): Row(close=D(10), is_suspended=False) for s in (S, other)},
        marks={}, suspended_days=set(), events={B: {S: CASH, other: CASH}},
        industries={B: {s: s for s in [*held, S, other]}},
    )
    for s in (S, other):
        book.recheck[s] = (B, locked.Instruction(A, s, 0, 600, 600, D(11), D(6650)))
    targets = book.follow_up_buys(B, inputs)
    assert targets == {S: 600, other: 600}
    book.next_close(B, inputs, extra=targets)
    assert len(book.pending) == 1 and not book.deferred_buys
    assert sum(o.reserved for o in book.pending.values()) <= book.cash
    assert book.stats["retry_ordered"] == 1 and book.counts["no_capacity"] == 1


def test_cash_postponed_substitution_counted_once_after_a_later_open():
    state, _ = try_book()
    book = study.Book(state.book.universe, state.book.costs)
    book.attach("substitute", {}, {})
    book.interventions[A, S] = "substitute"
    book.stats["substituted"] = 1
    book.policy = Row(
        status={(S, d): "normal" for d in [A, B, C]}, adjacent_keys=set(),
        bands={(S, C): ("stored", D(11), D(9))},
        check=lambda _: Row(can_buy=True, can_sell=True),
    )
    inputs = Row(
        quotes={(S, d): Row(
            close=D(10), open=D(10), high=D(11), low=D(9), is_suspended=False,
        ) for d in [A, B, C]},
        marks={}, suspended_days=set(), events={}, industries={d: {S: "bank"} for d in [A, B, C]},
    )
    book.daily.append(Row(trade_date=A, total_equity=D(50000)))
    book.cash = D(5000)
    book.freeze(A, inputs, {S: 600})
    assert book.deferred_buys and not book.pending
    book.daily.append(Row(trade_date=B, total_equity=D(50000)))
    book.cash = D(15000)
    book.next_close(B, inputs, extra=book.follow_up_buys(B, inputs))
    scenario = Row(
        apply_at_open=lambda *_: D(0), stress=Row(reject_quantity=lambda *_: False),
    )
    book.opening(C, inputs, scenario)
    assert [(t.signal_date, t.trade_date) for t in book.trades] == [(B, C)]
    assert book.stats["substitute_filled"] == book.stats["substitute_ordered"] == 1
