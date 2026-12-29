"""Synthetic B orders and sector history. No primary store, network or archived results."""

from copy import deepcopy
from dataclasses import replace
from decimal import Decimal as D
from types import MappingProxyType

import pytest

from scripts.research import pure_transition_journal as j
from tests.test_disclosed_stock_journal import Close
from tests.test_disclosed_stock_policy import DAYS, SECTOR, S, _menu, _prior, _report, environment

r, p = j.replay, j.policy


def _run(
    name=p.PRIMARY, *, reject=False, extra=False, stress=False, old=None, new=None,
    drop=None, stop=24, offset=0, gap=None, blocked=False, no_watch=False, sector=None,
):
    batch = environment()
    batch.policy.bands = {k: ("inferred_pre_close", D(11), D(9)) for k in batch.inputs.quotes}
    if reject:
        batch.inputs.quotes[S, DAYS[1]].open = D(11)
        batch.inputs.quotes[S, DAYS[7]].open = D(9)
    setup = r.study.ledger.Setup(name, 60, offset, extra, stress)
    book = r.Book(setup, batch.funds, trace=True)
    original = r.base.Book(setup, batch.funds, trace=True) if name in r.CONTROL else None
    before = old or _report(year=2023)
    current = new or _report(
        day=DAYS[5], batch_id=102, sha256="b"*64, parent_holder_net_profit=D(0),
        adjusted_parent_profit=D(-1), act_cash_flow_net=D(-2),
    )
    menus = {}
    for i, day in enumerate(DAYS[:stop]):
        industry = (sector or {}).get(i, SECTOR)
        batch.inputs.industries[day][S] = industry
        reports = {S: before if i < 6 else current} if gap != i else {}
        present = drop is None or i < drop
        raw = _menu(day, reports, names=(S,) if present else (), sector={S: industry})
        raw.close = Close(raw, None if no_watch and not present else industry)
        prior = DAYS[i-1] if i else None
        invalidated = {S: DAYS[5]} if i == 6 and blocked else {}
        menus[day] = r.Menu(
            day, (), raw.close, None, MappingProxyType(reports), prior,
            r._current(menus[prior]) if i else frozenset(), MappingProxyType(invalidated),
        )
        opts = r.queues(None, None, None, menus[day])
        assert tuple(opts) == r.NAMES
        book.step(batch.day(day), opts)
        if original:
            original.step(batch.day(day), {name: menus[day]})
            assert book.rights_prefix() == original.rights_prefix()
        elif i == 6:
            assert len(book.rights_prefix()["spent"]) == len(book.active.events)
    outcome = book.outcome(DAYS[:stop])
    if original:
        assert outcome == original.outcome(DAYS[:stop])
    return r.encoded(outcome), j._Period(DAYS[:stop], menus)


@pytest.mark.parametrize("name", r.CONTROL)
def test_unmodified_four_book_controls_match_every_outcome_field(name):
    _run(name)


@pytest.mark.parametrize("extra", [False, True])
@pytest.mark.parametrize("stress", [False, True])
def test_first_healthy_to_bad_event_and_actual_sale_day_reentry_once(extra, stress):
    row, period = _run(extra=extra, stress=stress, reject=True)
    clean = deepcopy(row)
    (counts, _, _), detail = j._account(row, period)
    event, = row["journal"]["exits"]
    assert event["signal"] == str(DAYS[6]) and event["filled"][0] == str(DAYS[8])
    assert event["orders"][0][4] == "limit_down" and counts["deterioration"]["orders"] == 2
    evidence = event["evidence"]
    assert evidence["previous_close"] == str(DAYS[5])
    assert evidence["previous"]["year"] == 2023 and evidence["report"]["year"] == 2024
    assert evidence["causes"] == list(p._CAUSES)
    assert detail["buy_rejections"] == {"limit_up": 1} and row == clean
    assert detail["reentry"]["sale_day_filled"] == detail["reentry"]["same_report_fills"] == 1
    assert 0 < detail["reentry"]["sale_friction"] < detail["reentry"]["round_trip_friction"]
    assert row["trades"] == 3 and D(row["tax"]) > 0
    assert row["journal"]["entries"][-1][:2] == [str(DAYS[8]), str(DAYS[9])]
    layer = j._layer(period, [(row, (j._account(row, period))) for _ in range(3)], extra, stress)
    assert layer["unique_company_years"] == layer["unique_sales"] == 1
    assert layer["sold_company_years"][S+"/2024"] == 3


def test_single_negative_filter_separates_buy_only_from_reentry_exclusion():
    x, px = _run(p.NEGATIVE)
    tx, ptx = _run(p.BOTH)
    assert not x["journal"]["exits"] and j._account(x, px)[1]["holding"]["position_closes"]
    assert tx["trades"] == 2 and len(tx["journal"]["exits"]) == 1
    checked = j._account(tx, ptx)[1]
    assert checked["entry_checks"]["negative"] > 0 and not checked["reentry"]["reacquired"]
    late, t = _run(p.NEGATIVE, offset=6)
    assert not late["trades"] and j._account(late, t)[1]["entry_checks"]["negative"] == 18


@pytest.mark.parametrize("name", p.NAMES)
@pytest.mark.parametrize("label", ["银行Ⅱ", "申万-4801", "UNKNOWN"])
def test_all_other_sectors_remain_in_original_b_queue_even_with_negative_data(name, label):
    row, period = _run(name, sector=dict.fromkeys(range(24), label), offset=6)
    detail = j._account(row, period)[1]
    assert row["trades"] == detail["entry_checks"]["other_fills"] == 1
    assert row["journal"]["buy_signals"][0]["report"] is None


def test_adverse_issuers_bought_before_first_observation_not_immediately_sold():
    for offset in (5, 6, 7):
        row, period = _run(offset=offset)
        assert row["trades"] == 1 and not row["journal"]["exits"]
        j._account(row, period)
    row, period = _run(p.BOTH, offset=6, gap=6)
    assert row["trades"] == 1
    assert j._account(row, period)[1]["entry_checks"]["negative"] == 0


@pytest.mark.parametrize("updates, expected", [
    ({"drop": 6}, "same_day_departure"),
    ({"gap": 5}, "no_reference"),
    ({"blocked": True}, "withdrawn"),
    ({"sector": {5: "银行Ⅱ"}}, "no_reference"),
    ({"sector": {6: "银行Ⅱ"}}, "other_industry"),
    ({"old": _report(year=2023, parent_holder_net_profit=D(0))}, "already_negative"),
    ({"old": _report(year=2023, adjusted_parent_profit=None)}, "incomplete"),
    ({"new": _report(day=DAYS[5], act_cash_flow_net=D(0))}, "still_healthy"),
    ({"new": _report(day=DAYS[5], act_cash_flow_net=D(-1), prior={})}, "missing_comparable"),
    ({"new": _report(day=DAYS[5], act_cash_flow_net=D(-1),
                     prior=_prior(2024, cash="100.01"))}, "different_comparable"),
])
def test_same_day_departure_and_invalid_or_late_anchors_never_defer_a_sale(updates, expected):
    row, period = _run(**updates)
    detail = j._account(row, period)[1]
    assert not row["journal"]["exits"]
    assert detail["holding"]["review_"+expected] == 1


def test_outside_shortlist_and_unranked_holdings_still_require_daily_review():
    row, period = _run(drop=2, no_watch=True, stop=7)
    detail = j._account(row, period)[1]
    assert row["pending"] == 1 and row["journal"]["exits"][0]["filled"] is None
    assert detail["holding"]["industry_from_ledger_only"] > 0
    row, period = _run(drop=2, no_watch=True)
    assert row["trades"] == 2 and j._account(row, period)[1]["holding"]["review_transition"] == 1


@pytest.mark.parametrize("bad", ["old", "new", "industry", "admission", "order", "prefix"])
def test_inconsistent_journal_receipts_executions_and_holding_labels_are_rejected(bad):
    row, period = _run()
    log = row["journal"]
    if bad == "old":
        log["exits"][0]["evidence"]["previous"]["sha256"] = "9"*64
    if bad == "new":
        log["exits"][0]["evidence"]["report"]["prior"]["2023"][p.annual.CASH] = "3"
    if bad == "industry":
        log["industry_changes"].append([str(DAYS[3]), S, "银行Ⅱ"])
    if bad == "admission":
        log["buy_signals"][0]["report"]["batch_id"] += 1
    if bad == "order":
        log["exits"][0]["orders"][0][3] = str(DAYS[6])
    if bad == "prefix":
        row["audit"]["review_transition"] += 1
    with pytest.raises(ValueError):
        j._account(row, period)


def test_announcement_or_future_version_is_never_known_on_decision_day():
    with pytest.raises(ValueError, match="public"):
        _run(new=_report(day=DAYS[6], year=2024))
    row, period = _run(new=replace(_report(), day=DAYS[5], adjusted_parent_profit=D(0)))
    assert j._account(row, period)[1]["causes"] == {"nonpositive_adjusted": 1}
