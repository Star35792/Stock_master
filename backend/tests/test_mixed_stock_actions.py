"""Independent inventory, FIFO and cash reconciliation on synthetic stock and ETF closes."""

import json
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import duckdb
import pytest

from app.backtest.stock_scenario import ExDateEvent, UnsettledStockAction
from scripts.research import mixed_stock_actions as mixed
from tests.test_main_board_account import DAYS, A, B, C, E, F, S
from tests.test_main_board_tax_account import example
from tests.test_match_main_board_starts import deferred
from tests.test_stock_settlement_delays import setup_case

T = "000001.SZ"
ETF = "512480.SH"
UNKNOWN = ExDateEvent(D(), D(), "unsupported")
CASH = ExDateEvent(D(1), D(), "cash_dividend")
NONE = mixed.suspension.Sources({}, {}, "empty")


def market(events=None, *, halted=(), days=DAYS, symbols=(S, T)):
    calendar = {s: [d for d in days if (s, d) not in halted] for s in symbols}
    bars = {
        (s, d): Row(
            symbol=s, trade_date=d, security_type="stock", adjust_type="none",
            quality_status="trusted", is_suspect=False, is_suspended=False, source_name="test",
            open=D(10), close=D(10),
        ) for s in calendar for d in calendar[s]
    }
    return mixed.replay.ReplayInputs(
        bars, calendar, {}, events or {}, {}, Row(status=dict.fromkeys(bars, "normal")),
        frozenset(halted),
    )


def settle(book, holdings, day, inputs, facts=NONE, *, buys=None, sells=None):
    buys, sells = buys or {}, sells or {}
    blocked = book.open(day, holdings, inputs, facts)
    assert isinstance(blocked, frozenset)
    assert blocked.isdisjoint(buys) and blocked.isdisjoint(sells)
    for names, sign in ((buys, 1), (sells, -1)):
        for s, q in names.items():
            holdings[s] = holdings.get(s, 0)+sign*q
            if not holdings[s]:
                del holdings[s]
    result = book.close(day, holdings, buys, sells)
    assert isinstance(result, D) and book.receivable == 0
    return blocked, result


@pytest.mark.parametrize("supplemental", [False, True])
def test_same_journal_and_tax_as_stock_only_across_segments(supplemental):
    previous, _ = example(mode="base", split=None)
    control = previous.book.reconciliation()
    book, holdings = mixed.Ledger(supplemental=supplemental), {ETF: 200}
    inputs = market({C: {S: CASH}})
    assert settle(book, holdings, A, inputs)[1] == 0
    assert settle(book, holdings, B, inputs, buys={S: 500})[1] == 0
    assert settle(book, holdings, C, inputs) == (frozenset({S}), D(500))
    assert holdings == {ETF: 200, S: 500}
    assert book.tax.summary()["pending_tax"] == D(100)
    second = market(days=DAYS[3:])
    holdings[ETF] = 100
    assert settle(book, holdings, E, second)[1] == 0
    assert settle(book, holdings, F, second, sells={S: 500})[1] == -100
    assert holdings == {ETF: 100}
    report = book.summary()
    assert report == book.summary()
    assert report["tax"] == {k: control[k] for k in report["tax"]}
    assert report["cash_paid"] == 500 and report["tax_debited"] == 100
    assert report["net_cash"] == 400 and report["deferred"] == 0
    assert json.loads(json.dumps(report, default=str))["tax"]["days"] == len(DAYS)


def test_exposure_accrues_on_original_date_but_only_real_reopening_releases_cash():
    prior = deferred("defer_floor", None)
    facts = prior.book.facts
    inputs = market({C: {S: UNKNOWN}}, halted={(S, C)})
    book, holdings = mixed.Ledger(supplemental=True), {}
    settle(book, holdings, A, inputs, facts)
    settle(book, holdings, B, inputs, facts, buys={S: 500})
    assert settle(book, holdings, C, inputs, facts) == (frozenset({S}), D())
    assert book.tax.summary()["gross"] == D("56.50") and not book.receivable
    right, = book.tax.lots[S][0].rights
    assert (right.ex_date, right.record_date, right.proxy) == (C, B, True)
    with pytest.raises(UnsettledStockAction, match="unsettled at end"):
        book.summary()
    assert settle(book, holdings, E, inputs, facts) == (frozenset({S}), D("56.50"))
    assert settle(book, holdings, F, inputs, facts, sells={S: 500})[1] == D("-11.30")
    report = book.summary()
    assert report["deferred"] == 1 and report["net_cash"] == D("45.20")
    assert report["examples"][1]["frozen_value"] == 5000


def test_multiday_suspension_freezes_both_entitlements_and_new_shares_have_no_old_tax():
    prior = setup_case()
    p = prior.inputs
    inputs = mixed.replay.ReplayInputs(
        p.quotes, p.calendar, p.marks, prior.events, prior.industries, p.audit,
        frozenset(p.suspended_days),
    )
    book, holdings = mixed.Ledger(supplemental=True), {ETF: 100}
    d1, d2, d3, d4, d5 = prior.days
    settle(book, holdings, d1, inputs, prior.facts)
    settle(book, holdings, d2, inputs, prior.facts, buys={S: 1000})
    for d in (d3, d4):
        assert settle(book, holdings, d, inputs, prior.facts) == (frozenset({S}), D())
        assert holdings == {ETF: 100, S: 1000}
    assert settle(book, holdings, d5, inputs, prior.facts) == (frozenset({S}), D("60.02"))
    assert holdings == {ETF: 100, S: 1200}
    old, credit = book.tax.lots[S]
    assert not old.rights[0].proxy and old.rights[0].record_date == d2
    assert credit.acquired == d5 and credit.quantity == 200 and not credit.rights
    d6 = d5+timedelta(days=3)
    assert settle(book, holdings, d6, market(days=[d6]), sells={S: 1200})[1] == -12
    report = book.summary()
    assert report["tax"]["sold_basis"] == D("60.02")
    assert report["tax"]["credit_shares"] == 200
    assert report["estimated_shares"] == report["deferred"] == report["grant_events"] == 1


@pytest.mark.parametrize("source", ["inputs", "facts", "missing", "conflict", "event"])
def test_suspended_rights_cannot_cross_batches_or_lose_evidence(source):
    inputs = market({C: {S: UNKNOWN}}, halted={(S, C)})
    facts = deferred("defer_floor", None).book.facts
    book, holdings = mixed.Ledger(supplemental=True), {}
    settle(book, holdings, B, inputs, facts, buys={S: 500})
    settle(book, holdings, C, inputs, facts)
    if source == "inputs":
        inputs = replace(inputs)
    elif source == "facts":
        facts = replace(facts)
    elif source == "missing":
        facts.states.pop((S, E))
    elif source == "conflict":
        inputs.quotes[S, E].is_suspended = True
    else:
        inputs.events[E] = {S: CASH}
    with pytest.raises(UnsettledStockAction):
        book.open(E, holdings, inputs, facts)
    assert holdings == {S: 500} and book.receivable == 0


@pytest.mark.parametrize("event,key", [
    (ExDateEvent(D(), D(".001"), "bonus_share", None, True), "estimated_shares"),
    (ExDateEvent(D(), D(), "unsupported", (D(".1"), D(2))), "declined_rights"),
])
def test_strict_block_and_supplemental_changes_never_share_state(event, key):
    inputs = market({C: {S: event}})
    for supplemental in (False, True):
        book, holdings = mixed.Ledger(supplemental=supplemental), {}
        settle(book, holdings, B, inputs, buys={S: 100})
        if not supplemental:
            with pytest.raises(UnsettledStockAction):
                book.open(C, holdings, inputs, NONE)
            assert book.tax.summary()["days"] == 1
        else:
            assert settle(book, holdings, C, inputs) == (frozenset({S}), D())
            report = book.summary()
            assert report[key] == 1 and not report["tax"]["credit_shares"]
        assert holdings == {S: 100}



def test_unresolved_action_is_atomic_across_multiple_tickers():
    bonus = ExDateEvent(D(), D(".1"), "bonus_share", None, True)
    events = {C: {T: bonus, S: UNKNOWN}}
    inputs = market(events)
    holdings, book = {ETF: 400}, mixed.Ledger(supplemental=True)
    settle(book, holdings, B, inputs, buys={S: 500, T: 300})
    with pytest.raises(UnsettledStockAction, match="unsupported held"):
        book.open(C, holdings, inputs, NONE)
    assert holdings == {S: 500, T: 300, ETF: 400}
    assert book.tax.positions == {S: 500, T: 300}
    assert book.summary()["tax"]["credit_shares"] == 0


@pytest.mark.parametrize("supplemental", [False, True])
def test_missing_untrusted_mark_or_unchecked_grant_cannot_settle(supplemental):
    for defect in ("missing", "bad", "mark", "unchecked"):
        holdings, book = {}, mixed.Ledger(supplemental=supplemental)
        inputs = market({C: {S: CASH}})
        settle(book, holdings, B, inputs, buys={S: 200})
        if defect == "missing":
            del inputs.quotes[S, C]
        elif defect == "bad":
            inputs.quotes[S, C].quality_status = "unconfirmed"
        elif defect == "mark":
            inputs.marks[S, C] = inputs.quotes[S, C]
        else:
            inputs.events[C][S] = ExDateEvent(D(), D(".5"), "bonus_share")
        with pytest.raises(UnsettledStockAction):
            book.open(C, holdings, inputs, NONE)
        assert holdings == {S: 200}


def test_ex_date_halt_and_unowned_unsupported_ticker_do_not_permit_a_fill():
    events = {C: {S: UNKNOWN, ETF: CASH}}
    inputs = market(events, halted={(T, C)})
    holdings, book = {ETF: 100}, mixed.Ledger()
    assert book.open(C, holdings, inputs, NONE) == frozenset({S, T})
    for symbol in (S, T, ETF, "688001.SH"):
        with pytest.raises(ValueError, match="invalid stock fill"):
            book.close(C, {symbol: 100}, {symbol: 100}, {})
    # An ETF conversion is entirely the ETF ledger's responsibility.
    holdings[ETF] = 200
    assert book.close(C, holdings, {}, {}) == 0
    assert book.tax.positions == {}


def test_batch_collections_are_reused_without_caching_stale_terms_or_retaining_inputs():
    from weakref import ref

    inputs = market({C: {S: CASH}}, halted={(T, C)})
    facts = mixed.suspension.Sources({}, {}, "test")
    assert ref(inputs)() is inputs and ref(facts)() is facts
    assert type(inputs.suspended_days) is frozenset
    assert frozenset(inputs.suspended_days) is inputs.suspended_days
    first, second = mixed.Ledger(), mixed.Ledger()
    assert first.open(C, {}, inputs, facts) is second.open(C, {}, inputs, facts)
    inputs.events[C].pop(S)
    assert mixed.Ledger().open(C, {}, inputs, facts) == frozenset({T})


@pytest.mark.parametrize("bad", [0, -1, True, "1", D(100)])
def test_only_whole_positive_quantities_enter_holdings_or_tax(bad):
    book, inputs = mixed.Ledger(), market()
    with pytest.raises(ValueError):
        book.open(A, {S: bad}, inputs, NONE)
    book.open(A, {}, inputs, NONE)
    with pytest.raises(ValueError):
        book.close(A, {}, {S: bad}, {})
    assert book.close(A, {}, {}, {}) == 0


def test_premature_close_duplicate_open_divergent_positions_and_uncovered_sale():
    inputs, holdings, book = market(), {}, mixed.Ledger()
    with pytest.raises(ValueError):
        book.close(B, holdings, {}, {})
    book.open(B, holdings, inputs, NONE)
    with pytest.raises(ValueError):
        book.open(C, holdings, inputs, NONE)
    with pytest.raises(ValueError):
        book.summary()
    with pytest.raises(ValueError):
        book.close(B, {S: 100}, {}, {})
    with pytest.raises(ValueError):
        book.close(B, holdings, {S: 100}, {S: 100})
    with pytest.raises(ValueError):
        book.close(B, holdings, {}, {S: 100})
    assert book.close(B, holdings, {}, {}) == 0
    with pytest.raises(ValueError):
        book.open(B, holdings, inputs, NONE)
    with pytest.raises(ValueError):
        book.open(C, {S: 100}, inputs, NONE)
    with pytest.raises(ValueError):
        book.open(C, {"300001.SZ": 100}, inputs, NONE)
    with pytest.raises(ValueError):
        mixed.Ledger(supplemental=1)


def test_no_premerger_small_board_purchase_and_no_stale_settlement():
    day = date(2021, 4, 1)
    inputs, book = market(days=[day]), mixed.Ledger()
    book.open(day, {}, inputs, NONE)
    with pytest.raises(ValueError):
        book.close(day, {"002013.SZ": 100}, {"002013.SZ": 100}, {})
    assert book.close(day, {}, {}, {}) == 0
    facts = deferred("defer_floor", None).book.facts
    inputs = market({C: {S: UNKNOWN}}, halted={(S, C)})
    holdings = {}
    settle(book, holdings, B, inputs, facts, buys={S: 100})
    with pytest.raises(UnsettledStockAction, match="missing ex-date quote"):
        book.open(C, holdings, inputs, facts)


def test_same_close_cash_less_tax_of_a_different_sale_and_fifo_across_batches():
    old, newer, record, today = date(2022, 3, 4), date(2024, 4, 11), A, B
    holdings, book = {}, mixed.Ledger()
    inputs = market(days=[old, newer])
    settle(book, holdings, old, inputs, buys={S: 100})
    settle(book, holdings, newer, inputs, buys={S: 200, T: 100})
    # New lots held for under one month earn the same gross, then pay at their own rate.
    recent = date(2025, 2, 7)
    settle(book, holdings, recent, market(days=[recent]), buys={S: 100})
    second = market({record: {S: CASH}, today: {T: CASH}})
    assert settle(book, holdings, record, second)[1] == 400
    assert settle(book, holdings, today, second, sells={S: 400})[1] == 60
    assert book.summary()["net_cash"] == 460
    assert book.summary()["tax"]["by_rate"] == {
        "20": dict(basis=D(100), tax=D(20)),
        "10": dict(basis=D(200), tax=D(20)),
        "0": dict(basis=D(100), tax=D()),
    }
    assert book.tax.positions == {T: 100}



def test_mark_is_not_permission_to_trade_and_a_new_batch_can_release_other_symbols():
    inputs = market()
    inputs.marks[S, A] = inputs.quotes.pop((S, A))
    book = mixed.Ledger()
    assert settle(book, {}, A, inputs)[0] == frozenset({S})
    assert settle(book, {}, B, market())[0] == frozenset()


def test_previous_real_mark_before_suspension_is_kept_for_later_ex_day():
    prior = setup_case(record_date=None)
    p, d = prior.inputs, prior.days
    action, = prior.facts.actions.pop((S, d[2]))
    action.ex_date = d[3]
    prior.facts.actions[S, d[3]] = [action]
    inputs = mixed.replay.ReplayInputs(
        p.quotes, p.calendar, p.marks, {d[3]: {S: UNKNOWN}}, prior.industries, p.audit,
        frozenset(p.suspended_days),
    )
    book, holdings = mixed.Ledger(supplemental=True), {}
    for i, day in enumerate(d):
        settle(book, holdings, day, inputs, prior.facts, buys={S: 1000} if i == 1 else None)
    assert book.summary()["net_cash"] == D("60.02")
    assert book.summary()["tax"]["days"] == 5
    assert book.summary()["examples"][1]["prior_close"] == D(10)



X, EX = mixed.SYMBOL, mixed.EX_DATE
WINDOW = [EX+timedelta(days=i) for i in (-1, 0, 1)]


@pytest.fixture
def overlap():
    with duckdb.connect(config={"threads": 1}) as con:
        con.execute("""
            CREATE TABLE actions(
              id BIGINT,symbol VARCHAR,ex_date DATE,action_type VARCHAR,cash_dividend DECIMAL(18,6),
              bonus_share_ratio DECIMAL(18,8),transfer_share_ratio DECIMAL(18,8),
              rights_issue_ratio DECIMAL(18,8),rights_issue_price DECIMAL(18,6),
              split_ratio DECIMAL(18,8),source_name VARCHAR,record_date DATE,
              payment_date DATE,source_event_id VARCHAR
            )
        """)
        con.executemany("INSERT INTO actions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", mixed.OVERLAP)
        yield con, market({EX: {X: UNKNOWN}}, days=WINDOW, symbols=(X, S))


def test_prepare_requires_exact_evidence_and_leaves_both_accounts_blocked_when_owned(overlap):
    con, source = overlap
    inputs, proof = mixed.prepare(con, source, WINDOW)
    assert inputs is source and inputs.events[EX][X] == UNKNOWN
    assert proof["overlap"]["ids"] == [46142, 46143] and not proof["overlap"]["resolved"]
    assert proof["observations"] == 2
    for supplemental in (False, True):
        book, shares = mixed.Ledger(supplemental=supplemental), {}
        settle(book, shares, WINDOW[0], inputs, buys={X: 100})
        with pytest.raises(UnsettledStockAction):
            book.open(EX, shares, inputs, NONE)
        assert shares[X] == 100 and not book.tax.summary()["gross"]
    assert settle(mixed.Ledger(), {}, EX, inputs) == (frozenset({X}), D())
    assert mixed.prepare(con, source, WINDOW[-1:])[1]["overlap"] is None
    assert mixed.prepare(con, source, [EX])[1]["observations"] == 2
    with pytest.raises(ValueError):
        mixed.prepare(con, source, WINDOW, object())


@pytest.mark.parametrize("change", [
    "UPDATE actions SET cash_dividend=.2 WHERE id=46142",
    "UPDATE actions SET id=1 WHERE id=46143",
    "UPDATE actions SET bonus_share_ratio=NULL,transfer_share_ratio=.3 WHERE id=46143",
    "UPDATE actions SET record_date='2024-06-26'",
    "UPDATE actions SET source_name='another'",
    "UPDATE actions SET rights_issue_price=NULL",
    "DELETE FROM actions WHERE id=46142",
    "INSERT INTO actions FROM actions WHERE id=46142",
])
def test_prepare_never_skips_mutations_of_ambiguous_key(overlap, change):
    con, inputs = overlap
    con.execute(change)
    with pytest.raises(ValueError, match="overlap"):
        mixed.prepare(con, inputs, WINDOW)


@pytest.mark.parametrize("symbol,day", [(X, WINDOW[0]), (X, WINDOW[2]), (S, EX)])
def test_unaffected_keys_still_require_full_original_control(overlap, symbol, day):
    con, inputs = overlap
    con.execute("""
        INSERT INTO actions(id,symbol,ex_date,action_type,cash_dividend,source_name)
        VALUES(3,?,?,'cash_dividend',1,'source')
    """, [symbol, day])
    inputs.events.setdefault(day, {})[symbol] = CASH
    assert mixed.prepare(con, inputs, WINDOW)[1]["observations"] == 3
    con.execute("UPDATE actions SET payment_date=ex_date WHERE id=3")
    with pytest.raises(ValueError, match="explicit settlement chronology"):
        mixed.prepare(con, inputs, WINDOW)


def test_preflight_never_substitutes_a_stale_symbol_event(overlap):
    con, inputs = overlap
    inputs.events[EX][X] = CASH
    with pytest.raises(ValueError, match="placeholder"):
        mixed.prepare(con, inputs, WINDOW)
