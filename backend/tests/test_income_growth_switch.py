"""Paired annual reports, actual orders and one-time H queue changes on synthetic books."""

from dataclasses import replace
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from app.backtest.stock_scenario import ExDateEvent
from app.strategies.income_filings import Change
from scripts.research import (
    income_growth_switch as rule,
    income_turnover,
    lake_replay_audit as audit,
)
from scripts.research.mixed_candidate_queue import Pick
from tests.test_pure_peer_switch import BACKUP, DAYS, NEW, OLD, SYMBOLS, _sample


def _reports(*, bank=False, weak=False, year=2024, earlier=0, later=1):
    result = {}
    for i, (s, stamp) in enumerate(((OLD, earlier), (NEW, later))):
        fields = (
            dict(npl_pct=D("1.2") if i and not weak else D("1.5"), prior_npl_pct=D("1.6"))
            if bank
            else dict(cash=D(120 if i and not weak else 105), prior_cash=D(100))
        )
        result[s] = Change(
            s,
            DAYS[stamp],
            year,
            i + 1,
            ("b" if i else "a") * 64,
            "bank" if bank else "ordinary",
            D(120 if i else 110),
            D(100),
            **fields,
        )
    return result


def _run(
    name=rule.NAME,
    *,
    end=8,
    reports=None,
    queue=None,
    labels=None,
    problem="",
    stress=False,
    supplemental=False,
):
    batch, _ = _sample()
    setup = audit.study.ledger.Setup(name, 60, 0, supplemental, stress)
    book = audit.AuditedBook(setup, batch.funds, trace=True)
    if name in rule.ARMS:
        book.active = rule.policy(name)
    book.stocks = income_turnover.Ledger(supplemental=supplemental)
    batch.inputs.events.clear()
    if problem == "action":
        batch.inputs.events[DAYS[3]] = {OLD: ExDateEvent(D(".20"), D(), "cash_dividend")}
    if problem == "lower":
        batch.inputs.quotes[OLD, DAYS[3]].open = D(9)
    if problem == "upper":
        batch.inputs.quotes[NEW, DAYS[4]].open = D(11)
    if problem == "expensive":
        batch.inputs.quotes[NEW, DAYS[3]].close = D(100)
    if problem == "reprice":
        for d in DAYS[3:]:
            bar = batch.inputs.quotes[NEW, d]
            bar.open = bar.close = D(12)
            bar.high, bar.low = D("13.2"), D("10.8")
            batch.policy.bands[NEW, d] = ("test", bar.high, bar.low)

    current = _reports()
    for i, d in enumerate(DAYS[:end]):
        current = (reports or {}).get(i, current)
        visible = {s: report for s, report in current.items() if report.day < d}
        industries = batch.inputs.industries[d]
        industries.update({OLD: "半导体", NEW: "乘用车", BACKUP: "半导体"})
        industries.update((labels or {}).get(i, {}))
        names = (queue or {}).get(i, SYMBOLS[:8] if not i else (BACKUP, NEW))
        picks = tuple(Pick(s, industries[s], D(1), "income") for s in names)
        menu = Row(day=d, close={"income": picks}, filings=visible)
        book.step(batch.day(d), {name: menu})
        assert book.failure is None and menu.close["income"] is picks
    row = book.outcome(DAYS[:end])
    parsed = audit.base.report._values(audit.base.encoded(row), end - 1)
    assert parsed["exit_fills"] == row["audit"]["exit_fills"]
    income_turnover.by_symbol(book, row)
    return book, row


@pytest.mark.parametrize("name", rule.ARMS)
@pytest.mark.parametrize("stress", [False, True])
@pytest.mark.parametrize("supplemental", [False, True])
def test_sale_signal_and_actual_replacement_use_different_closes_and_budgets(
    name, stress, supplemental
):
    book, row = _run(name, stress=stress, supplemental=supplemental, problem="reprice")
    (sale,) = row["journal"]["exits"]
    (buy,) = row["journal"]["switches"]
    proof, a = sale["evidence"], row["audit"]
    assert sale["symbol"] == OLD and proof["target"] == NEW and proof["rank"] == 2
    assert proof["quantity"] == 500 and proof["year"] == 2024
    assert proof["opened"] == proof["target_report"]["day"] == DAYS[1]
    assert sale["signal"] == DAYS[2] and sale["filled"][0] == buy["signal"] == DAYS[3]
    assert buy["valid"] and buy["opened"] == DAYS[4] and buy["status"] == "filled"
    assert buy["quantity"] * buy["price"] + buy["cost"] <= buy["reserve"]
    assert a["growth_valid"] == a["growth_orders"] == a["growth_fills"] == 1
    assert book.active.used == {(OLD, 2024), (NEW, 2024)}
    if name == rule.ORDINARY_QUEUE:
        assert not buy["priority"] and not buy["hit"] and a["growth_other"] == 1
        assert buy["symbol"] == BACKUP and book.holdings[BACKUP] == 500
    else:
        assert buy["priority"] and buy["hit"] and a["growth_hits"] == 1
        assert buy["symbol"] == NEW and buy["quantity"] == book.holdings[NEW] == 400


@pytest.mark.parametrize("bank", [False, True])
def test_profit_control_only_relaxes_the_secondary_growth_comparison(bank):
    reports = {0: _reports(bank=bank, weak=True)}
    labels = {i: {OLD: "银行Ⅱ", NEW: "申万-4801"} for i in range(8)} if bank else None
    _, h = _run("exit_daily", reports=reports, labels=labels)
    for name in (rule.NAME, rule.ORDINARY_QUEUE):
        _, row = _run(name, reports=reports, labels=labels)
        assert row["path_sha256"] == h["path_sha256"] and not row["journal"]["exits"]
    _, row = _run(rule.PROFIT, reports=reports, labels=labels)
    assert row["audit"]["growth_hits"] == 1
    report = row["journal"]["exits"][0]["evidence"]["target_report"]
    assert ("npl_pct" in report) == bank and ("cash" in report) != bank


@pytest.mark.parametrize("fault", ["old", "new", "label", "left"])
def test_sale_persists_but_priority_is_lost_if_either_report_or_sector_changes(fault):
    revised = _reports()
    symbol = OLD if fault == "old" else NEW
    if fault in ("old", "new"):
        revised[symbol] = replace(revised[symbol], batch_id=11, sha256="c" * 64)
    labels = {3: {NEW: "银行Ⅱ"}} if fault == "label" else None
    queue = {3: (BACKUP,)} if fault == "left" else None
    _, row = _run(reports={3: revised}, labels=labels, queue=queue)
    (detail,) = row["journal"]["switches"]
    assert not detail["valid"] and not detail["priority"]
    assert detail["symbol"] == BACKUP and row["audit"]["growth_other"] == 1


def test_valid_target_that_no_longer_fits_is_skipped_without_changing_later_rank():
    _, row = _run(problem="expensive")
    (detail,) = row["journal"]["switches"]
    assert detail["priority"] and detail["valid"] and not detail["hit"]
    assert detail["symbol"] == BACKUP


@pytest.mark.parametrize("problem", ["lower", "action"])
def test_rejected_sale_uses_a_single_intent_and_checks_evidence_at_actual_sale(problem):
    _, row = _run(problem=problem, reports={4: {}})
    (sale,) = row["journal"]["exits"]
    (detail,) = row["journal"]["switches"]
    assert len(sale["orders"]) == 2 and row["audit"]["exit_rejects"] == 1
    assert sale["filled"][0] == detail["signal"] == DAYS[4]
    assert not detail["valid"] and detail["symbol"] == BACKUP
    assert detail["tax"] == row["tax"] == (D(20) if problem == "action" else D())
    assert [f[1] for f in row["trace"]["fills"][8:]] == DAYS[4:6]


@pytest.mark.parametrize("next_queue", [(NEW,), (BACKUP, NEW)])
def test_no_second_priority_or_immediate_hit_after_a_rejected_buy(next_queue):
    book, row = _run(problem="upper", queue={4: next_queue})
    (detail,) = row["journal"]["switches"]
    assert detail["status"] == "rejected" and detail["reason"] == "limit_up"
    assert detail["symbol"] == NEW and detail["valid"] and not detail["hit"]
    assert row["audit"]["growth_rejects"] == 1 and not row["audit"]["growth_hits"]
    assert next_queue[0] in book.holdings and row["journal"]["entries"][-1][0] == DAYS[4]


def test_empty_sale_close_does_not_claim_a_later_natural_target_purchase():
    book, row = _run(queue={3: (), 4: (NEW,)})
    (detail,) = row["journal"]["switches"]
    assert detail["status"] == "no_order" and not detail["hit"] and NEW in book.holdings
    assert row["audit"]["growth_no_order"] == 1 and not row["audit"]["growth_orders"]


def test_ordinary_queue_can_immediately_hit_the_target_without_a_valid_report():
    _, row = _run(reports={3: {}}, queue={3: (NEW,)})
    (detail,) = row["journal"]["switches"]
    assert detail["hit"] and not detail["valid"] and not detail["priority"]
    assert detail["symbol"] == NEW and row["audit"]["growth_hits"] == 1


@pytest.mark.parametrize("end,status", [(3, "unsold"), (4, "pending"), (5, "filled")])
def test_consumed_reports_and_outstanding_orders_are_not_fills(end, status):
    book, row = _run(end=end)
    (detail,) = row["journal"]["switches"]
    assert detail["status"] == status and detail["hit"] == (end == 5)
    assert row["audit"]["exit_pending"] == int(end == 3)
    assert row["audit"]["growth_pending"] == int(end == 4)
    assert (detail["valid"] is None) == (end == 3)
    assert book.active.used == {(OLD, 2024), (NEW, 2024)}


@pytest.mark.parametrize("fresh", [True, False])
def test_reentry_resets_the_announcement_clock_for_a_new_fiscal_year(fresh):
    reports = {0: _reports(year=2023), 4: _reports(earlier=3, later=5 if fresh else 3)}
    _, row = _run(reports=reports, queue={3: (OLD,)}, end=9)
    exits = row["journal"]["exits"]
    assert row["audit"]["growth_same"] == 1 and len(exits) == 1 + int(fresh)
    if fresh:
        assert exits[1]["evidence"]["opened"] == DAYS[4] and exits[1]["signal"] == DAYS[6]


@pytest.mark.parametrize("rebought", [True, False])
def test_both_legs_are_consumed_even_if_the_original_target_was_never_bought(rebought):
    reports = _reports()
    extra = BACKUP if rebought else SYMBOLS[1]
    reports[extra] = replace(
        reports[NEW if rebought else OLD],
        symbol=extra,
        day=DAYS[4],
        batch_id=11,
        sha256="c" * 64,
    )
    book, row = _run(
        rule.ORDINARY_QUEUE,
        reports={4: reports},
        queue={3: (OLD if rebought else BACKUP,)},
        labels={i: {extra: "半导体"} for i in range(4, 8)},
    )
    assert (OLD if rebought else BACKUP) in book.holdings
    assert NEW not in book.holdings and len(row["journal"]["exits"]) == 1
    assert book.active.used == {(OLD, 2024), (NEW, 2024)}


def test_reconciliation_rejects_a_changed_fee_or_fiscal_identity():
    book, _ = _run()
    original = book.fills[-1]
    book.fills[-1] = (*original[:6], original[6] + D(".01"), *original[7:])
    with pytest.raises(ValueError, match="frozen order"):
        book.active.finish(book)
    book.fills[-1] = original
    book.active.used = {(OLD, 2024), (BACKUP, 2024)}
    with pytest.raises(ValueError, match="growth pair journal"):
        book.active.finish(book)


def test_unfilled_seats_and_missing_freshness_keep_h_unchanged():
    for options in (
        dict(queue={i: SYMBOLS[:7] for i in range(8)}),
        dict(reports={0: _reports(later=0)}),
    ):
        _, row = _run(**options)
        _, h = _run("exit_daily", **options)
        assert not row["journal"]["switches"] and row["path_sha256"] == h["path_sha256"]
    with pytest.raises(ValueError, match="unknown"):
        rule.policy("exit_daily")
