"""No market access. Exercise real trades, clocks, cash, FIFO and unsupported actions."""

from copy import deepcopy
from datetime import date
from decimal import Decimal as D
from itertools import product
from types import SimpleNamespace as Row

import pytest

from app.backtest.stock_scenario import ExDateEvent, UnsettledStockAction
from scripts.research import replay_pure_entry_jinke as r
from tests.test_mixed_stock_actions import CASH, NONE, UNKNOWN, T, market, settle
from tests.test_pure_entry_portfolio import B, _sample

j = r.j
BINDING = "a"*64


def _inputs(monkeypatch):
    # The standard synthetic menu can buy only B. Isolate the exact issuer alias for this test.
    monkeypatch.setattr(j, "SYMBOL", B)
    monkeypatch.setattr(j, "BLOCK", f"unsupported held action for {B} on {j.EX}")
    menus, batch = _sample(start=date(2025, 9, 8))
    batch.catalog.can_add = lambda _, d, status: status == "normal"
    inputs = batch.inputs
    inputs.events[j.EX] = {B: j.EVENT}
    inputs.calendar = {B: [d for d in menus if d != j.RECORD]}
    inputs.quotes.pop((B, j.RECORD))
    inputs.suspended_days = batch.confirmed_halts = frozenset({(B, j.RECORD)})
    for day in (j.PRIOR, j.EX):
        bar = inputs.quotes[B, day]
        bar.open, bar.high, bar.low, bar.close = j.BARS[day]
        bar.pre_close, bar.source_name = None, "history"
        batch.policy.bands[B, day] = j.BANDS[day]
        batch.policy.status[B, day] = "st"
    for day in (j.PRIOR, j.RECORD, j.EX):
        queues = menus[day].close.queues
        queues.update(dict.fromkeys(queues, ()))
    return menus, batch


def _target(interval=60, supplemental=False, stress=False):
    return dict(
        name=r.NOW, interval=interval, supplemental=supplemental, stress=stress,
        offset=0, first_signal="2025-09-08", blocked=j.BLOCK, completed_closes=4,
    )


def _trial(monkeypatch, *, change=None, later=False):
    menus, batch = _inputs(monkeypatch)
    days = list(menus)
    h = Row(funds=batch.funds, tape=dict.fromkeys(days, (None, None)), panel=dict.fromkeys(days))
    if change:
        change(batch)
    if later:
        batch.inputs.events[days[6]] = {B: UNKNOWN}
    batch.proof = dict(
        start=str(days[0]), end=str(days[-1]), sessions=len(days), stock_universe="a"*64,
    )
    grid = product((20, 60), (False, True), (False, True))
    targets = [(i, _target(*args)) for i, args in enumerate(grid)]
    monkeypatch.setattr(r.venue, "batches", lambda *a, **k: [batch])
    rows, receipts = r._replay(h, days, menus, None, targets, BINDING, None)
    monkeypatch.setattr(r, "RECEIPTS", r._receipts(rows))
    return days, targets, rows, receipts


def test_both_clocks_and_all_settlements_apply_once_and_preserve_fifo_and_costs(monkeypatch):
    days, targets, rows, _ = _trial(monkeypatch)
    assert len(rows) == 8
    r._verify_rows(days, targets, rows, BINDING)
    for row in rows:
        note, result = row["usage"], row["outcome"]
        assert note["added"] == 0 and note["after"] == note["held"] > 0
        assert D(note["mark_change"]) == D("-.04")*note["held"]
        assert result["journal"]["inventory"][B][0] == note["held"]
        assert result["trades"] == 1 and D(result["fees"]["commission"]) > 0
        assert result["grants"] == result["declined"] == 0
        assert not D(result["tax"]) and not D(result["stock_gross"])


def test_later_unsupported_action_retains_failure_and_does_not_allocate_a_return(monkeypatch):
    days, targets, rows, _ = _trial(monkeypatch, later=True)
    r._verify_rows(days, targets, rows, BINDING)
    assert all(
        row["outcome"]["completed_closes"] == 6 and "total" not in row["outcome"]
        for row in rows
    )


@pytest.mark.parametrize("problem", [
    "halt", "quoted_halt", "old_close", "prior_permission", "new_reference", "new_close",
    "new_band", "new_status", "price", "different_kind", "cash", "grant", "pre_event",
])
def test_changed_market_controls_or_other_terms_fail_closed(monkeypatch, problem):
    menus, batch = _inputs(monkeypatch)
    inputs = batch.inputs
    day = j.RECORD if problem in ("halt", "quoted_halt") else (
        j.PRIOR if problem in ("old_close", "prior_permission", "pre_event") else j.EX
    )
    key = B, day
    if problem == "halt":
        batch.confirmed_halts = frozenset()
    elif problem == "quoted_halt":
        inputs.quotes[key] = inputs.quotes[B, j.PRIOR]
    elif problem in ("old_close", "new_close"):
        inputs.quotes[key].close += D(".01")
    elif problem in ("prior_permission", "new_status"):
        batch.policy.status[key] = "normal"
    elif problem == "new_reference":
        inputs.quotes[key].pre_close = D("1.45")
    elif problem == "new_band":
        batch.policy.bands[key] = j.BANDS[j.PRIOR]
    else:
        inputs.events[day] = {B: {
            "price": ExDateEvent(D(), D(), "unsupported", (D(".1"), D("2"))),
            "different_kind": UNKNOWN,
            "cash": ExDateEvent(D(".1"), D(), "rights_issue"),
            "grant": ExDateEvent(D(), D(1), "rights_issue"),
            "pre_event": j.EVENT,
        }[problem]}
    with pytest.raises(ValueError):
        j.observe(batch.day(day))


def test_control_must_reproduce_interruption_and_prefix_before_exception(monkeypatch):
    menus, batch = _inputs(monkeypatch)
    path = r._Path(Row(funds=batch.funds), list(menus), (0, _target()), BINDING)
    for day in list(menus)[:4]:
        path.step(batch.day(day), {r.NOW: menus[day]})
    path.book.cash += D(".01")
    with pytest.raises(ValueError, match="pre-event"):
        path.step(batch.day(j.EX), {r.NOW: menus[j.EX]})


@pytest.mark.parametrize("supplemental", [False, True])
def test_event_keeps_the_veto_and_does_not_suppress_other_dividends(supplemental):
    old, s = date(2025, 9, 8), j.SYMBOL
    d = market(
        {j.EX: {s: j.EVENT, T: CASH}}, days=[old, j.PRIOR, j.RECORD, j.EX],
        symbols=(s, T), halted={(s, j.RECORD)},
    )
    held, book = {}, j._Ledger(supplemental, BINDING)
    settle(book, held, old, d, buys={T: 100, s: 200})
    settle(book, held, j.PRIOR, d)
    lots = book.tax.lots[s]
    assert settle(book, held, j.RECORD, d) == ({s}, D())
    book.registered = j.balance(Row(stocks=book, holdings=held))
    assert settle(book, held, j.EX, d) == ({s, T}, D(100))
    assert d.events[j.EX][s] == j.EVENT and book.tax.lots[s] == lots
    assert book.summary()["cash_paid"] == 100 and book.summary()["declined_rights"] == 0
    assert book.summary()["grant_events"] == 0
    assert book._actions.count(book.used) == 1
    with pytest.raises(ValueError):
        book.open(j.EX, held, d, NONE)


def test_simultaneous_unproven_event_cannot_be_resolved_by_the_exception():
    s = j.SYMBOL
    data = market(
        {j.EX: {s: j.EVENT, T: UNKNOWN}}, days=[j.PRIOR, j.RECORD, j.EX],
        symbols=(s, T), halted={(s, j.RECORD)},
    )
    held, book = {}, j._Ledger(False, BINDING)
    settle(book, held, j.PRIOR, data, buys={s: 100, T: 100})
    settle(book, held, j.RECORD, data)
    with pytest.raises(ValueError, match="record balance"):
        book.open(j.EX, held, data, NONE)
    book.registered = j.balance(Row(stocks=book, holdings=held))
    with pytest.raises(UnsettledStockAction, match=T):
        book.open(j.EX, held, data, NONE)
    assert book.used is None and book.tax.positions == held


def _notice():
    terms = dict(
        record_date=str(j.RECORD), resume_date=str(j.EX), original_holder_new_shares=0,
        cash_distribution_declared=False, holder_cash_per_share=None, holder_tax_per_share=None,
    )
    return dict(
        symbol=j.SYMBOL, strategy_input=False, plan=terms,
        execution=dict(
            **terms, reference_adjusted=False, prior_close="1.45", record_suspended=True,
            manager_registered_shares=5_294_365_816,
        ),
    )


def test_issuer_identity_is_required_even_with_economically_plausible_fields(monkeypatch):
    notice, market = _notice(), j._market()
    with pytest.raises(ValueError, match="unverified Jinke proof"):
        j.bind(notice, market)
    monkeypatch.setattr(j.issuer, "validate", lambda _: None)
    assert len(j.bind(notice, market)) == 64
    for key in ("bridge_sha256", "status_sha256", "action_sha256"):
        with pytest.raises(ValueError, match="market"):
            j.bind(notice, dict(market, **{key: "0"*64}))
    for key, value in (
        ("holder_cash_per_share", "0.01"), ("holder_tax_per_share", "0"),
        ("original_holder_new_shares", 1), ("reference_adjusted", True),
        ("record_suspended", False), ("cash_distribution_declared", True),
    ):
        proof = deepcopy(notice)
        proof["execution"][key] = value
        with pytest.raises(ValueError):
            j.bind(proof, market)


@pytest.fixture
def sealed(monkeypatch):
    days, targets, rows, batches = _trial(monkeypatch)
    proof, market = _notice(), j._market()
    monkeypatch.setattr(j.issuer, "validate", lambda _: None)
    binding = j.bind(proof, market)
    monkeypatch.setattr(r, "AGE", 4)
    monkeypatch.setattr(r, "OFFSETS", (0,))
    monkeypatch.setattr(r.first.pairs, "OFFSETS", (0,))
    for item in rows:
        item["usage"]["evidence_sha256"] = binding
    accounts = [row for _, row in targets]
    for name in r.entry.NAMES:
        if name != r.NOW:
            accounts.extend(dict(deepcopy(line["outcome"]), name=name) for line in rows)
    source = dict(
        names=list(r.entry.NAMES), batches=batches, windows=[],
        continuous=dict(start=str(days[0]), end=str(days[-1]), accounts=accounts),
    )
    # The short synthetic clock cannot use either sealed production hash.
    monkeypatch.setattr(r, "_source", lambda base, ds: ("x"*64, r._targets(base, ds)))
    monkeypatch.setattr(r.report, "_contract", lambda _: None)
    monkeypatch.setattr(r, "RECEIPTS", r._receipts(rows))
    sidecar = r._report(source, days, r._source(source, days), proof, market, rows, batches)
    monkeypatch.setattr(r, "SEALED", r.policy.archive._canonical(sidecar))
    return source, sidecar, proof, days


def test_projection_keeps_two_orthogonal_views_and_no_fabricated_prior_return(sealed, monkeypatch):
    original, side, proof, days = sealed
    prior = deepcopy(original)
    old = next(row for row in prior["continuous"]["accounts"] if row["name"] == "old")
    old["declined"] = 1
    prior["non_subscription"] = dict(affected=1, completed=1)
    monkeypatch.setattr(r, "_declined", lambda *args: prior)
    snapshots = r.digest([original, prior, side])
    result = r.apply(original, side, proof=proof)
    adjusted = r.apply(original, side, proof=proof, rights={})
    assert "non_subscription" not in result
    assert adjusted["non_subscription"] == prior["non_subscription"]
    for before, view in ((original, result), (prior, adjusted)):
        info = view["jinke_settlement"]
        assert info["affected"] == info["completed"] == 8 and info["unchanged"] == 48
        assert view["continuous"]["accounts"][8:] == before["continuous"]["accounts"][8:]
        assert r._targets(before, days) and view["continuous"]["blocks"] == []
    assert adjusted["continuous"]["accounts"][:8] == result["continuous"]["accounts"][:8]
    checks = r.audit(original, side, proof=proof, rights={})
    for view in checks["views"].values():
        assert len(view["continuous"]) == 40
        for item in view["continuous"]:
            assert item["original"]["paired"] == 0
            assert item["original"]["median_total_delta"] is None
            assert item["projected"] == item["recovered_only"]
            assert item["projected"]["paired"] == 1
    assert r.digest([original, prior, side]) == snapshots


@pytest.mark.parametrize("damage", [
    "missing", "duplicate", "cash", "tax", "held", "date", "later", "market", "listed",
    "different_clock", "prefix", "metadata", "batches", "changed_source",
])
def test_internal_reverification_of_sidecar_and_target_cohort(sealed, damage):
    original, side, proof, _ = sealed
    first = side["rows"][0]
    if damage == "missing":
        side["rows"].pop()
    elif damage == "duplicate":
        side["rows"][1] = deepcopy(first)
    elif damage in ("cash", "tax"):
        first["usage"][damage+"_effect"] = ".01"
    elif damage == "held":
        first["usage"].update(held=0, after=0)
    elif damage == "date":
        first["usage"]["record_date"] = str(j.PRIOR)
    elif damage == "later":
        first["outcome"] = dict(first["original"], completed_closes=5)
    elif damage == "different_clock":
        first["outcome"]["equity_sha256"] = "a"*64
    elif damage == "listed":
        first["original"]["completed_closes"] -= 1
    elif damage == "market":
        side["market"]["status_sha256"] = "0"*64
    elif damage == "prefix":
        first["prefix_sha256"] = ""
    elif damage == "metadata":
        side["pit_verified"] = True
    elif damage == "batches":
        side["batches"][0]["sessions"] -= 1
    else:
        original["continuous"]["accounts"][0]["blocked"] = "other"
    side["rows_sha256"] = r.digest(side["rows"])
    with pytest.raises(ValueError):
        r.apply(original, side, proof=proof)


@pytest.mark.parametrize("damage", [
    "inventory", "dividends", "tax", "execution_day", "prefix", "lots", "mark", "quantity",
])
def test_resigned_twins_are_not_authentication_and_row_checks_are_independent(sealed, damage):
    original, side, proof, days = sealed
    targets = r._targets(original, days)
    for link in side["rows"]:
        row = link["outcome"]
        if row["stress"] or row["supplemental"]:
            continue
        log = row["journal"]
        if damage == "inventory":
            log["inventory"][B][0] = 901
        elif damage == "dividends":
            log["inventory"][B][2] = "555"
        elif damage == "tax":
            row["tax"] = "1.00"
        elif damage == "execution_day":
            log["buy_signals"][0]["execution_day"] = str(j.EX)
        elif damage == "prefix":
            link["prefix_sha256"] = "f"*64
        elif damage == "lots":
            link["usage"]["lots_sha256"] = "f"*64
        elif damage == "mark":
            log["inventory"][B][1] = "1.49"
        else:
            link["usage"] = j.usage(side["evidence_sha256"], 901, link["usage"]["lots_sha256"])
    side["rows_sha256"] = r.digest(side["rows"])
    with pytest.raises(ValueError, match="2202"):
        r.apply(original, side, proof=proof)
    with pytest.raises(ValueError, match="2202"):
        r.audit(original, side, proof=proof, rights={})
    reason = "frozen Jinke rows" if damage in ("prefix", "lots") else (
        "inventory|portfolio gains|purchase"
    )
    with pytest.raises(ValueError, match=reason):
        r._verify_rows(days, targets, side["rows"], side["evidence_sha256"])
