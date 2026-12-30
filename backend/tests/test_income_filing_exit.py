"""Synthetic filing vintages and end-to-end orders through the frozen H book."""

from dataclasses import asdict, dataclass, replace
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from scripts.research import income_filing_exit as rule, income_turnover
from tests.test_income_holdings import DAYS, SYMBOLS, S, _book, audit
from tests.test_income_risk import _Close

T = SYMBOLS[1]


@dataclass(frozen=True, slots=True)
class Filing:
    symbol: str = S
    day: date = DAYS[1]
    sector: str = "ordinary"
    year: int = 2024
    batch_id: int = 41
    sha256: str = "a" * 64
    profit_down: bool = True
    confirmed: bool = True
    profit: D = D("18.45")


def _run(updates, *, arm=rule.ORDINARY, labels=None, picks=None, end=8, block=None, offset=0):
    book, batch = _book(name=arm, offset=offset)
    if arm != "exit_daily":
        book.active = rule.policy(arm)
    book.stocks = income_turnover.Ledger()
    if block != "action":
        batch.inputs.events.clear()
    if block == "reject":
        batch.inputs.quotes[S, DAYS[3]].open = D(9)
    for i, day in enumerate(DAYS[:end]):
        batch.inputs.industries[day].update({S: (labels or {}).get(i, "电力"), T: "电力"})
        market = batch.day(day)
        if block == "defer" and i == 2:
            market._limits[S] = (None, None)
        close = _Close(market, (picks or {}).get(i, (S,)), {})
        menu = Row(day=day, close=close, filings=updates.get(i, {}))
        book.step(market, {arm: menu})
        assert book.failure is None
    row = book.outcome(DAYS[:end])
    income_turnover.by_symbol(book, row)
    parsed = audit.base.report._values(audit.base.encoded(row), end - 1)
    assert parsed["exit_fills"] == book.audit["exit_fills"]
    return book, row


@pytest.mark.parametrize("arm", rule.ARMS)
@pytest.mark.parametrize("down,confirmed", [(False, False), (True, False), (True, True)])
def test_control_only_relaxes_the_second_fundamental_test(arm, down, confirmed):
    bank = arm in (rule.BANK, rule.BANK_CONTROL)
    control = arm in (rule.ORDINARY_CONTROL, rule.BANK_CONTROL)
    item = Filing(sector="bank" if bank else "ordinary", profit_down=down, confirmed=confirmed)
    labels = {1: "申万-4801", 2: "银行Ⅱ"} if bank else {1: "电力", 2: "电池"}
    _, row = _run({2: {S: item}}, arm=arm, labels=labels)
    assert row["audit"]["filing_comparable"] == 1
    if not (down if control else confirmed):
        assert row["trades"] == 1 and not row["journal"]["exits"]
        return
    (event,) = row["journal"]["exits"]
    assert event["reason"] == arm.removeprefix("exit_")
    assert event["signal"] == DAYS[2] and event["filled"] == (DAYS[3], D(10))
    assert event["evidence"] == dict(
        asdict(item),
        previous_close=DAYS[1],
        previous_industry=labels[1],
        current_industry=labels[2],
    )
    assert event["reentry"] == dict(signal=DAYS[3], day=DAYS[4], quantity=500, price=D(10))
    assert row["audit"]["filing_reentries"] == 1


def test_publication_window_includes_weekend_and_previous_close_but_excludes_today():
    previous, today = date(2025, 4, 4), date(2025, 4, 7)
    for d in range(3, 9):
        item = Filing(day=date(2025, 4, d))
        assert rule._comparable(item, S, item.sector, previous, today) is (4 <= d < 7)


@pytest.mark.parametrize(
    "item",
    [
        None,
        Filing(symbol=T),
        Filing(sector="bank"),
        Filing(day=DAYS[0]),
        Filing(day=DAYS[2]),
        Filing(day=DAYS[3]),
        Filing(year=2025),
        Filing(batch_id=0),
        Filing(sha256="a" * 63),
        Filing(profit_down=False, confirmed=True),
        Filing(confirmed=1),
    ],
)
def test_no_sale_on_missing_mismatched_or_invalid_evidence(item):
    _, row = _run({2: {S: item}}, arm=rule.ORDINARY_CONTROL)
    assert row["trades"] == 1 and not row["journal"]["exits"]


@pytest.mark.parametrize("i", [1, 2])
@pytest.mark.parametrize("label", [None, "银行Ⅱ"])
def test_both_adjacent_closes_need_applicable_industries_no_late_catch_up(i, label):
    _, row = _run({2: {S: Filing()}, 3: {S: Filing()}}, labels={i: label})
    assert not row["journal"]["exits"]


@pytest.mark.parametrize("arm", rule.ARMS)
def test_new_buy_and_rank_loss_alone_leave_h_unchanged(arm):
    item = Filing(
        day=DAYS[2], sector="bank" if arm in (rule.BANK, rule.BANK_CONTROL) else "ordinary"
    )
    updates = {3: {S: item}, 4: {S: item}}
    choices = dict(
        offset=2,
        picks={i: () for i in range(3, 8)},
        labels={i: "银行Ⅱ" for i in range(8)} if item.sector == "bank" else None,
    )
    _, row = _run(updates, arm=arm, **choices)
    _, h = _run(updates, arm="exit_daily", **choices)
    assert row["trades"] == 1 and row["path_sha256"] == h["path_sha256"]


@pytest.mark.parametrize("block", ["reject", "defer"])
def test_two_exits_are_independent_and_persist_after_industry_or_report_changes(block):
    updates = {2: {T: Filing(symbol=T), S: Filing()}}
    picks = {i: () if i else (S, T) for i in range(8)}
    _, row = _run(updates, picks=picks, labels={3: "银行Ⅱ"}, block=block)
    first, second = row["journal"]["exits"]
    assert first["signal"] == second["signal"] == DAYS[2]
    assert first["filled"][0] == DAYS[4] and second["filled"][0] == DAYS[3]
    assert first["deferred"] == ([DAYS[2]] if block == "defer" else [])
    if block == "reject":
        assert first["orders"][0][-1] == "limit_down"
    assert row["audit"]["exit_signals"] == row["audit"]["exit_fills"] == 2
    assert row["audit"]["exit_orders"] == (3 if block == "reject" else 2)
    assert row["audit"]["exit_unresolved"] == 0


def test_same_fiscal_year_cannot_sell_again_after_reentry_or_revision():
    item = Filing()
    revised = replace(item, day=DAYS[5], batch_id=42, sha256="b" * 64)
    _, row = _run({2: {S: item}, 6: {S: revised}})
    assert row["audit"]["exit_fills"] == row["audit"]["filing_reentries"] == 1
    assert row["journal"]["exits"][0]["evidence"]["batch_id"] == 41


def test_a_new_fiscal_year_can_trigger_after_reentry():
    first = Filing(year=2023)
    next_year = Filing(day=DAYS[5], batch_id=42, sha256="b" * 64)
    _, row = _run({2: {S: first}, 6: {S: next_year}}, end=9)
    assert [e["evidence"]["year"] for e in row["journal"]["exits"]] == [2023, 2024]
    assert row["audit"]["exit_fills"] == row["audit"]["filing_reentries"] == 2


def test_ex_date_rejection_preserves_the_intent_and_sale_pays_deferred_tax():
    _, row = _run({3: {S: Filing(day=DAYS[2])}}, block="action")
    (event,) = row["journal"]["exits"]
    assert event["orders"][0][-1] == "action_or_halt"
    assert event["filled"][0] == DAYS[5]
    assert row["stock_gross"] == D(50) and row["tax"] == D(10)
    assert row["final"] == D(50040) - row["friction"]


def test_pending_and_actual_vacancy_follow_h_without_a_reserved_replacement():
    updates = {2: {S: Filing()}}
    book, row = _run(updates, end=3)
    assert S in book.holdings and not row["journal"]["exits"][0]["filled"]
    assert row["audit"]["exit_pending"] == row["audit"]["exit_unresolved"] == 1
    book, row = _run(updates, picks={i: (T,) for i in range(3, 8)})
    assert book.holdings == {T: 500}
    assert "reentry" not in row["journal"]["exits"][0]


def test_only_registered_arms_are_allowed():
    with pytest.raises(ValueError, match="unknown"):
        rule.policy("exit_daily")
