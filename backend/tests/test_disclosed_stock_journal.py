"""Synthetic original annual reports and the real research book, without database access."""

import json
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from scripts.research import disclosed_stock_journal as journal
from tests.test_disclosed_stock_policy import DAYS, SECTOR, S, _menu, _report, environment
from tests.test_pure_stock_journal import _empty_result

replay, base = journal.replay, journal.base
NAME = "exit_v_deterioration"


class Close(dict):
    def __init__(self, menu, industry):
        super().__init__(menu.close)
        self.trends = {S: (None, None)}
        self.watch = {S: Row(industry=industry) if industry else None}


def _run(
    name=NAME, *, stress=False, supplemental=False, rejected=True, stop=24, unknown=False,
    news=None, original=None, offset=0,
):
    batch = environment()
    for day in DAYS:
        batch.inputs.industries[day][S] = SECTOR
    batch.policy.bands = {key: ("inferred_pre_close", D(11), D(9)) for key in batch.inputs.quotes}
    if rejected:
        batch.inputs.quotes[S, DAYS[1]].open = D(11)
    batch.inputs.quotes[S, DAYS[7]].open = D(9)
    book = replay.Book(
        base.ledger.Setup(name, 60, offset, supplemental, stress), batch.funds, trace=True,
    )
    original = original or _report(year=2023)
    news = news or _report(
        day=DAYS[5], batch_id=102, sha256="b" * 64, parent_holder_net_profit=D(0),
        adjusted_parent_profit=D(-1), act_cash_flow_net=D(-2),
    )
    menus = {}
    for i, day in enumerate(DAYS[:stop]):
        reports = {S: original} if i < 6 else {S: news} if i == 6 else {}
        menu = _menu(day, reports, names=(S,) if i < 3 else ())
        menu.close = Close(menu, None if unknown and i >= 3 else SECTOR)
        menus[day] = menu
        book.step(batch.day(day), {name: menu})
    return replay.encoded(book.outcome(DAYS[:stop])), journal._Period(DAYS[:stop], menus)


@pytest.mark.parametrize("stress", [False, True])
@pytest.mark.parametrize("supplemental", [False, True])
@pytest.mark.parametrize("route", ["b", "v"])
def test_buy_and_sell_rejections_execution_and_holding_reviews(stress, supplemental, route):
    row, period = _run(f"exit_{route}_sustained", stress=stress, supplemental=supplemental)
    original = deepcopy(row)
    checked = journal._account(row, period)
    data = journal._layer(period, [(row, checked)], supplemental, stress)
    assert row == original
    assert data["buy_rejections"] == {"limit_up": 1}
    assert data["buys"]["filled"] == data["buys"]["rejected"] == 1
    assert data["entry_checks"]["eligible"] == 2
    assert data["holding"]["position_closes"] == 6
    assert data["holding"]["awaiting_sale"] == 1
    assert data["holding"]["new_report"] == data["holding"]["exit_signals"] == 1
    reasons = "nonpositive_parent+nonpositive_adjusted+negative_operating_cash"
    assert data["causes"] == data["causes_filled"] == {reasons: 1}
    assert data["rejections"] == {"limit_down": 1}
    assert data["total"]["orders"] == 2 and data["total"]["fills"] == 1
    assert data["total"]["after"]["20"]["too_late"] == 1


def test_missing_sector_proof_and_pending_exit_counted_separately():
    row, period = _run(unknown=True, stop=8)
    (counts, _, sold), details = journal._account(row, period)
    assert not sold and counts["deterioration"]["unresolved"] == 1
    assert counts["deterioration"]["pending"] == 1
    assert details["holding"]["unattributed"] == 3
    assert details["holding"]["industry_from_exit_only"] == 1
    assert sum(details["causes_filled"].values()) == 0


def test_pending_buy_is_neither_rejected_nor_executed():
    row, period = _run(offset=1, stop=2, rejected=False)
    _, details = journal._account(row, period)
    assert details["buys"]["pending"] == 1
    assert not row["trades"] and details["buys"]["orders"] == 1


def test_deferred_buy_is_not_a_sent_order_or_a_missed_execution():
    row, period = _run(offset=1, stop=2, rejected=False)
    event, = row["journal"]["buy_signals"]
    event.pop("limit")
    event.pop("quantity")
    event["status"] = "deferred"
    row["audit"].update(buy_deferred=1, orders=0)
    row["pending"] = 0
    data = journal._layer(period, [(row, journal._account(row, period))], False, False)
    assert data["buys"] == dict(signals=1, orders=0, deferred=1, filled=0, rejected=0, pending=0)


@pytest.mark.parametrize("name", ["exit_b_industry", "exit_b_profit", "exit_v_cash"])
def test_hold_controls_have_no_active_exit(name):
    row, period = _run(name, rejected=False)
    (_, _, sales), detail = journal._account(row, period)
    assert detail["holding"]["no_active_exit_rule"] == 23
    assert not sales and not detail["causes"]


@pytest.mark.parametrize("change", [False, True])
def test_cash_and_peer_actual_auctions_sector_quota_and_shared_account_evidence(
    monkeypatch, change,
):
    monkeypatch.setattr(base.pairs, "OFFSETS", (0,))
    peer, cash = journal.policy.SAME_INDUSTRY, journal.policy.PRIMARY
    other = "600001.SH"
    batch = environment()
    menus, rows = {}, []
    for day in DAYS:
        batch.inputs.industries[day].update({S: SECTOR, other: SECTOR})
        bar = deepcopy(batch.inputs.quotes[S, day])
        bar.symbol = other
        batch.inputs.quotes[other, day] = bar
        batch.policy.status[other, day] = "normal"
        for code in (S, other):
            batch.policy.bands[code, day] = ("inferred_pre_close", D(11), D(9))
        menu = _menu(
            day, {S: _report(act_cash_flow_net=D(60)), other: _report(other, batch_id=105)},
            names=(S, other) if change else (other, S),
        )
        menu.close = Close(menu, SECTOR)
        menus[day] = menu
    period = journal._Period(DAYS, menus)
    for name in (cash, peer):
        for extra, stress in base.report.SCENARIOS:
            book = replay.Book(
                base.ledger.Setup(name, 60, 0, extra, stress), batch.funds, trace=True,
            )
            for day in DAYS:
                book.step(batch.day(day), {name: menus[day]})
            row = replay.encoded(book.outcome(DAYS))
            _, info = journal._account(row, period)
            assert info["buys"]["filled"] == 1
            assert row["journal"]["entries"][0][2] == (S if change and name == peer else other)
            rows.append(row)
    result = journal._industry_control({"accounts": rows}, period)
    assert result["lists"]["candidate_places"] == len(DAYS)
    assert result["lists"]["changed_days"] == (len(DAYS) if change else 0)
    for layer in result["by_settlement"]:
        assert layer["paired"] == 1 and layer["changed_executions"] == int(change)
        for n in (cash, peer):
            assert layer["acquired"][n] == {
                SECTOR: {"fills": 1, "notional": D(5000), "seat_days": len(DAYS)-1},
            }
    if change:
        rows[0]["execution_sha256"] = rows[4]["execution_sha256"]
    rows[0]["final"] = "1"
    with pytest.raises(ValueError, match="same fills|identical industry"):
        journal._industry_control({"accounts": rows}, period)


@pytest.mark.parametrize("updates,reason", [
    ({"adjusted_parent_profit": None}, "incomplete_report"),
    ({"parent_holder_net_profit": D(0)}, "not_profitable"),
    ({"act_cash_flow_net": D("99.99")}, "cash_shortfall"),
    ({"prior": {}}, "incomplete_comparisons"),
])
def test_candidate_denial_counts_use_only_that_document(updates, reason):
    row, period = _run("exit_b_sustained", original=_report(year=2023, **updates))
    _, detail = journal._account(row, period)
    assert detail["entry_checks"][reason] == 3 and not row["trades"]
    row["audit"]["entry_" + reason] -= 1
    with pytest.raises(ValueError, match="candidate filters"):
        journal._account(row, period)


@pytest.mark.parametrize("cash, label", [(D(0), "new_report"), (None, "incomplete_report")])
def test_new_report_with_zero_or_missing_cash_does_not_sell(cash, label):
    item = _report(day=DAYS[5], batch_id=102, sha256="b" * 64, act_cash_flow_net=cash)
    row, period = _run(news=item)
    _, detail = journal._account(row, period)
    assert detail["holding"][label] == 1
    assert not detail["causes"] and detail["holding"]["missing_report"] == 17


@pytest.mark.parametrize("damage", [
    "same_day", "receipt", "issuer", "quantity", "rank", "limit", "order_hash", "buy_reason",
    "exit_proof", "exit_causes", "exit_day", "buy_count", "holding_count", "missing_exit",
])
def test_modified_decision_time_identity_order_or_account_evidence_rejected(damage):
    row, period = _run()
    rejected, entry = row["journal"]["buy_signals"]
    event, = row["journal"]["exits"]
    if damage == "same_day":
        period.reports[6][S] = _report(day=DAYS[6], act_cash_flow_net=D(-2))
    elif damage == "issuer":
        period.reports[6][S] = _report(symbol="600001.SH", act_cash_flow_net=D(-2))
    elif damage == "receipt":
        entry["report"]["batch_id"] += 1
    elif damage == "quantity":
        entry["quantity"] -= 100
    elif damage == "rank":
        entry["rank"] = 2
    elif damage == "limit":
        entry["limit"] = "10.99"
    elif damage == "order_hash":
        row["orders_sha256"] = "0" * 64
    elif damage == "buy_reason":
        rejected["result"] = "above_limit"
    elif damage == "exit_proof":
        event["evidence"]["report"]["sha256"] = "a" * 64
    elif damage == "exit_causes":
        event["evidence"]["causes"].pop()
    elif damage == "exit_day":
        event["signal"] = str(DAYS[7])
    elif damage == "buy_count":
        row["audit"]["buy_rejects"] += 1
    elif damage == "holding_count":
        row["audit"]["holding_days"] += 1
    elif damage == "missing_exit":
        row["journal"]["exits"].clear()
    with pytest.raises(ValueError):
        journal._account(row, period)


def test_public_audit_rechecks_disclosures_and_all_seven_clocks(monkeypatch):
    monkeypatch.setattr(base.pairs, "OFFSETS", (0,))
    result, _ = _empty_result(monkeypatch)
    days = [date(2021, 1, 1) + timedelta(days=i) for i in range(1440)]
    queues = dict.fromkeys(base.selection.ARMS, ())
    pick = base.orders.rank.Pick(S, SECTOR, D(0), "value")
    watch = base.selection.Watch(
        None, D(1), D(1), 0, 0, None, SECTOR, None, None, None, None, None,
    )
    close = base.selection.Close(queues, {S: (None, None)}, {S: watch}, 1, 0, 0, "1" * 64)
    menus = {}
    for day in days:
        current = close
        if day == days[0]:
            current = base.selection.Close(
                {**queues, "value": (pick,)}, close.trends, close.watch, 1, 0, 0, "2" * 64,
            )
        menus[day] = replay.base.Menu(day, (), current, None)
    reports = {d: {} for d in days}
    reports[days[0]] = {S: _report(year=2019)}
    enriched, proof = replay.prepare(menus, reports)
    panel = base.selection.evidence(days, {d: menus[d].close for d in days})
    config = replay.rules(replay.encoded(replay.base.rules(panel, {})), proof, {"sample": True})
    result.update(version=replay.SOURCE, plan=replay.PLAN, names=list(replay.NAMES), rules=config)
    for window in [result["continuous"], *result["windows"]]:
        controls = [r for r in window["accounts"] if r["name"] == "exit_daily"]
        rows = [r for r in window["accounts"] if r["name"] != "exit_daily"]
        for name in (*replay.CONTROL[2:], *journal.policy.NAMES):
            for ref in controls:
                row = deepcopy(ref)
                row["name"] = name
                if name in journal.policy.NAMES:
                    row["journal"]["buy_signals"] = []
                    row["orders_sha256"] = replay.digest([])
                rows.append(row)
        window["accounts"] = rows
    result["data"]["common_calendar"] = panel["calendar"]
    monkeypatch.setattr(base.report.panel, "INPUT_SHA", base.costs.digest(result["data"]))
    audited = journal.audit(result, enriched)
    json.dumps(audited, default=str, allow_nan=False)
    assert len(audited["windows"]) == 6 and len(audited["groups"]) == 17
    matched = audited["continuous"]["industry_control"]
    assert matched["lists"] == config["disclosures"]["industry_control"]
    assert matched["lists"]["nonempty_days"] == 1 and matched["lists"]["changed_days"] == 0
    assert matched["by_settlement"][0]["identical_list_offsets"] == [0]
    assert audited["continuous"]["groups"][NAME]["daily_pairs"] == 4
    assert audited["groups"][NAME][0]["entry_checks"]["eligible_without_buy_signal"] == 1
    result["rules"]["disclosures_sha256"] = "f" * 64
    with pytest.raises(ValueError, match="unmatched stock"):
        journal.audit(result, enriched)
