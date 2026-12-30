"""Synthetic annual signals on the original close, freezer and opening auction."""

from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from types import MappingProxyType, SimpleNamespace as Row

import pytest

from scripts.research import income_filing_entry as rules
from tests.test_income_holdings import DAYS, SYMBOLS, _book, orders

A, B, C, E, F, G, H, LAST = SYMBOLS
CHIP, CARS = "半导体", "乘用车"


def _filing(s, weak=False, sector="ordinary", **overrides):
    values = dict(
        symbol=s,
        sector=sector,
        year=2024,
        day=date(2025, 3, 31),
        batch_id=1,
        sha256="a" * 64,
        profit_down=weak,
        confirmed=weak,
    )
    return Row(**(values | overrides))


def _menu(labels, filings, day=DAYS[0]):
    picks = tuple(orders.rank.Pick(s, k, D(1), "income") for s, k in labels.items())
    return Row(day=day, close={"income": picks}, filings=MappingProxyType(filings))


def _names(queue):
    return tuple(p.symbol for p in queue)


def test_only_confirmed_names_and_last_covered_peers_leave_each_industry():
    labels = {A: CHIP, B: CARS, C: CHIP, E: CHIP, F: CARS, G: CHIP, H: "银行Ⅱ", LAST: CHIP}
    filings = {
        A: _filing(A, True),
        B: _filing(B, True),
        C: _filing(C, True),
        E: _filing(E, profit_down=True),
        F: _filing(F),
        G: _filing(G, True, "bank"),
        H: _filing(H, True, "bank"),
    }
    menu = _menu(labels, filings)
    r = rules.screen(menu, "ordinary")
    assert _names(r.main) == (E, F, G, H, LAST)
    assert _names(r.control) == (A, B, G, H, LAST)
    assert (r.valid, r.missing, r.invalid, r.profit_down) == (5, 1, 1, 4)
    assert _names(menu.close["income"]) == SYMBOLS
    assert _names(rules.screen(menu, "bank").main) == (A, B, C, E, F, G, LAST)


def test_bank_labels_share_a_quota_but_never_use_uncovered_or_nonbank_names():
    labels = {A: "银行Ⅱ", B: "申万-4801", C: "银行Ⅱ", E: CARS}
    items = {s: _filing(s, s == A, "bank") for s in (A, B, E)}
    r = rules.screen(_menu(labels, items), "bank")
    assert (r.valid, r.missing, r.invalid) == (2, 1, 0)
    assert _names(r.main) == (B, C, E)
    assert _names(r.control) == (A, C, E)


@pytest.mark.parametrize(
    "damage",
    [
        dict(day=DAYS[0]),
        dict(day=DAYS[1]),
        dict(day=date(2024, 12, 31)),
        dict(year=2022),
        dict(symbol=B),
        dict(sector="bank"),
        dict(batch_id=True),
        dict(sha256="no"),
        dict(profit_down=False),
        dict(confirmed=1),
    ],
)
def test_unusable_reports_do_not_create_or_satisfy_a_quota(damage):
    r = rules.screen(_menu({A: CHIP, B: CHIP}, {A: _filing(A, True, **damage)}), "ordinary")
    assert r.invalid == r.missing == 1
    assert r.valid == r.profit_down == 0
    assert _names(r.main) == _names(r.control) == (A, B)


def test_old_year_expires_in_may_and_no_fallback_for_unknown_or_corrupt_inputs():
    reports = {A: _filing(A, True, day=date(2024, 4, 1), year=2023)}
    menu = _menu({A: CHIP}, reports, date(2025, 4, 30))
    assert not rules.screen(menu, "ordinary").main
    menu.day = date(2025, 5, 1)
    assert _names(rules.screen(menu, "ordinary").main) == (A,)
    with pytest.raises(ValueError, match="sector"):
        rules.screen(menu, "other")
    with pytest.raises(ValueError, match="policy"):
        rules.policy("exit_daily")
    pick = menu.close["income"][0]
    for bad in ((pick, pick), (replace(pick, source="value"),)):
        menu.close["income"] = bad
        with pytest.raises(ValueError):
            rules.screen(menu, "ordinary")


def _start(name, **kwargs):
    book, batch = _book(name=name, **kwargs)
    book.active = rules.policy(name)
    return book, batch


def _step(book, batch, items=None, symbols=()):
    day = DAYS[len(book.days)]
    labels = {s: batch.inputs.industries[day][s] for s in symbols}
    menu = _menu(labels, items or {}, day)
    book.step(batch.day(day), {book.setup.name: menu})
    assert not book.failure
    assert _names(menu.close["income"]) == symbols
    assert sum(o.reserve for o in book.pending) <= book.cash


@pytest.mark.parametrize("name", rules.ARMS)
def test_no_coverage_keeps_h_exactly_offset_and_full_book_skip_screening(name):
    book, batch = _start(name, offset=2)
    h, _ = _book(name="exit_daily", offset=2)
    for day in DAYS:
        for i, s in enumerate(SYMBOLS):
            batch.inputs.industries[day][s] = (CHIP, CARS, "银行Ⅱ", "申万-4801")[i // 2]
        for b in (book, h):
            _step(b, batch, symbols=SYMBOLS)
        assert book.chain.digest() == h.chain.digest()
    assert book.active.budget == orders.DEFAULT_BUDGET
    assert book.audit["filing_closes"] == 1 and book.audit["filing_missing"] == 4
    assert book.outcome(DAYS)["journal"] == h.outcome(DAYS)["journal"]


@pytest.mark.parametrize("name", rules.ARMS)
def test_held_name_can_supply_quota_but_is_never_sold(name):
    book, batch = _start(name)
    sector = book.active.sector
    for day in DAYS:
        batch.inputs.industries[day].update(
            dict.fromkeys((A, B), CHIP if sector == "ordinary" else "银行Ⅱ")
        )
    _step(book, batch, symbols=(A,))
    _step(book, batch, {A: _filing(A, True, sector), B: _filing(B, False, sector)}, (A, B))
    assert book.holdings == {A: 500}
    assert [o.symbol for o in book.pending] == ([] if book.active.control else [B])
    assert book.audit["filing_removed"] == book.audit["filing_pair_queue_changed"] == 1
    assert book.audit["filing_pair_targets_changed"] == 1
    assert book.audit["filing_h_targets_changed"] == int(book.active.control)
    assert not book.active.live and not book.active.events


@pytest.mark.parametrize("weak", [F, G])
def test_tail_removals_can_change_the_queue_without_affecting_a_single_target(weak):
    book, batch = _start(rules.ORDINARY)
    group = SYMBOLS[:6]
    batch.inputs.industries[DAYS[0]].update(dict.fromkeys(group, CHIP))
    _step(book, batch, {s: _filing(s, s == weak) for s in group}, group)
    assert [o.symbol for o in book.pending] == list(group[:4])
    a = book.audit
    assert a["filing_removed"] == a["filing_filter_closes"] == 1
    assert a["filing_pair_queue_changed"] == int(weak != G)
    assert a["filing_h_targets_changed"] == a["filing_pair_targets_changed"] == 0


@pytest.mark.parametrize("stress", [False, True])
@pytest.mark.parametrize("last_close", [False, True])
def test_added_name_tracks_industry_cap_rejection_retry_and_unfilled_last_order(stress, last_close):
    book, batch = _start(rules.ORDINARY, stress=stress)
    group = SYMBOLS[:5]
    reports = {s: _filing(s, s == A) for s in group}
    batch.inputs.quotes[F, DAYS[1]].open = D(11)
    for i, day in enumerate(DAYS):
        batch.inputs.industries[day].update(dict.fromkeys(group, CHIP))
        available = day == DAYS[-1] if last_close else i < 2
        _step(book, batch, reports, group if available else ())
        if available:
            assert book.pending[-1].symbol == F
            assert sum(o.reserve for o in book.pending) + book.stock_mv <= D(".4") * book.equity[-1]
    row = book.outcome(DAYS)
    a = row["audit"]
    assert a["filing_added_orders"] == a["filing_h_targets_changed"] == (1 if last_close else 2)
    assert a["filing_added_pending"] == int(last_close)
    assert a["filing_added_fills"] == a["filing_added_rejects"] == int(not last_close)
    assert not row["journal"]["exits"]
    if not last_close:
        assert a["reject_limit_up"] == 1
        assert [e[2] for e in row["journal"]["entries"]] == list(group[1:])
    assert book.outcome(DAYS)["audit"]["filing_added_orders"] == (1 if last_close else 2)
