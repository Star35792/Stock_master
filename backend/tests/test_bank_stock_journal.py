"""Exercise actual personal-rate auctions, bank eligibility and independent journal checks."""

from copy import deepcopy
from decimal import Decimal as D

import pytest

from scripts.research import bank_stock_journal as j
from tests.test_bank_stock_policy import BANK, OLD, _report
from tests.test_disclosed_stock_journal import Close
from tests.test_disclosed_stock_policy import DAYS, SECTOR, S, _menu, environment

policy, replay = j.policy, j.replay


def _run(
    name=policy.EXIT, *, news=None, initial=None, extra=False, stress=False,
    initial_sector=OLD, after=BANK, stop=24, reject=True, no_watch=False,
):
    batch = environment()
    batch.policy.bands = {k: ("inferred_pre_close", D(11), D(9)) for k in batch.inputs.quotes}
    if reject:
        batch.inputs.quotes[S, DAYS[1]].open = D(11)
        batch.inputs.quotes[S, DAYS[7]].open = D(9)
    setup = replay.study.ledger.Setup(name, 60, 0, extra, stress)
    book = replay.Book(setup, batch.funds, trace=True)
    initial = initial or _report(year=2023)
    news = news or _report(
        day=DAYS[5], batch_id=102, sha256="b"*64, npl_ratio=D("1.24"),
        provision_coverage_ratio=D("245.90"),
    )
    menus = {}
    for i, day in enumerate(DAYS[:stop]):
        industry = initial_sector if i < 3 else after
        batch.inputs.industries[day][S] = industry
        menu = _menu(
            day, {S: initial if i < 6 else news}, names=(S,) if i < 3 else (), sector={S: industry},
        )
        menu.close = Close(menu, None if no_watch and i >= 3 else industry)
        menus[day] = menu
        book.step(batch.day(day), {name: menu})
        if i == 0:
            pending = book.rights_prefix()["pending_reports"][S]
            assert pending == (initial.evidence() if initial_sector in policy.BANKS else None)
        if i == 2 and name == policy.EXIT:
            assert (S in book.rights_prefix()["held_reports"]) == (initial_sector in policy.BANKS)
    return replay.encoded(book.outcome(DAYS[:stop])), j._Period(DAYS[:stop], menus)


@pytest.mark.parametrize("extra", [False, True])
@pytest.mark.parametrize("stress", [False, True])
def test_annual_confirmation_survives_departure_from_b_queue_and_rejected_sale(extra, stress):
    row, period = _run(extra=extra, stress=stress)
    old = deepcopy(row)
    (counts, _, _), details = j._account(row, period)
    event, = row["journal"]["exits"]
    assert event["signal"] == str(DAYS[6]) and event["filled"][0] == str(DAYS[8])
    assert event["orders"][0][4] == "limit_down"
    assert event["evidence"]["previous"]["year"] == 2023
    assert event["evidence"]["report"]["year"] == 2024
    cause = "npl_up_and_coverage_down"
    assert details["causes"] == details["causes_filled"] == {cause: 1}
    assert details["buy_rejections"] == {"limit_up": 1}
    assert details["holding"]["new_year"] == details["holding"]["industry_changes"] == 1
    assert counts["deterioration"]["orders"] == 2 and old == row
    assert row["fees"]["commission"] == "2" and row["trades"] == 2 and D(row["tax"]) > 0


@pytest.mark.parametrize("changes,causes", [
    ({"npl_ratio": D("1.24")}, []), ({"provision_coverage_ratio": D(100)}, []),
    ({"parent_holder_net_profit": D(80)}, []),
    ({"parent_holder_net_profit": D(0), "npl_ratio": None}, []),
    ({"parent_holder_net_profit": D(-1), "prior_parent_holder_net_profit": None}, []),
    ({"parent_holder_net_profit": D(-1)}, ["nonpositive_parent"]),
    ({"npl_ratio": D(2), "provision_coverage_ratio": D(150), "parent_holder_net_profit": D(0)},
     ["nonpositive_parent", "npl_up_and_coverage_down"]),
])
def test_complete_new_fiscal_year_required_and_neither_single_ratio_forces_sale(changes, causes):
    revised = _report(day=DAYS[5], batch_id=151, sha256="f"*64, **changes)
    row, period = _run(news=revised, reject=False, no_watch=True)
    _, details = j._account(row, period)
    assert details["holding"]["industry_from_ledger_only"] > 0
    assert bool(row["journal"]["exits"]) == bool(causes)
    if causes:
        assert row["journal"]["exits"][0]["evidence"]["causes"] == causes
    else:
        assert row["trades"] == 1


@pytest.mark.parametrize("name", policy.NAMES[:-1])
def test_quality_and_all_buy_controls_are_hold_only(name):
    row, period = _run(name)
    _, details = j._account(row, period)
    assert not details["causes"] and row["trades"] == 1
    assert details["entry_checks"]["bank_fills"] == 1
    assert details["holding"]["no_active_exit_rule"] == len(DAYS)-2


def test_bank_control_matches_actual_filled_seat_days_and_rejects_account_drift(monkeypatch):
    monkeypatch.setattr(j.base.pairs, "OFFSETS", (0,))
    accounts = []
    for extra, stress in j.base.report.SCENARIOS:
        for name in (policy.PRIMARY, policy.PEER):
            row, period = _run(name, extra=extra, stress=stress)
            accounts.append(row)
    prior = deepcopy(accounts)
    result = j._quota(period, dict(accounts=accounts))
    assert prior == accounts and result["lists"]["changed_days"] == 0
    for layer in result["by_settlement"]:
        assert layer["offsets"] == [0] and layer["changed_executions"] == 0
        assert layer["acquired"][policy.PRIMARY] == layer["acquired"][policy.PEER]
        assert layer["acquired"][policy.PRIMARY]["bank_seat_days"] == len(DAYS)-2
    # On identical permitted lists, rejection labels may differ but trades cannot.
    accounts[0]["audit"]["entry_quality_decline"] = 1
    accounts[1]["audit"]["entry_bank_quota"] = 1
    assert j._quota(period, dict(accounts=accounts)) == result
    accounts[1]["execution_sha256"] = "c"*64
    with pytest.raises(ValueError, match="identical bank lists"):
        j._quota(period, dict(accounts=accounts))


def test_same_year_revision_unknown_label_or_missing_anchor_cannot_force_a_sale():
    row, period = _run(initial=_report())
    assert not row["journal"]["exits"]
    assert j._account(row, period)[1]["holding"]["no_new_year"] == len(DAYS)-2
    row, period = _run(after="unknown")
    assert j._account(row, period)[1]["holding"]["not_bank"] > 0
    assert not row["journal"]["exits"]
    row, period = _run(initial_sector=SECTOR, initial=_report())
    assert j._account(row, period)[1]["holding"]["first_reference"] == 1
    assert row["journal"]["buy_signals"][0]["report"] is None
    assert not row["journal"]["exits"]


def test_pending_and_undelivered_bank_sells_do_not_release_cash_or_the_seat():
    row, period = _run(stop=8)
    counts, details = j._account(row, period)
    assert counts[0]["deterioration"]["pending"] == 1
    assert details["causes_filled"]["npl_up_and_coverage_down"] == 0
    assert S in row["trace"]["holdings"] and row["pending"] == 1


@pytest.mark.parametrize("bad", ["receipt", "earlier", "new", "industry", "proof", "count", "log"])
def test_financial_evidence_and_industry_switches_are_bound_to_account_history(bad):
    row, period = _run()
    event = row["journal"]["exits"][0]
    if bad == "receipt":
        row["journal"]["buy_signals"][0]["report"]["batch_id"] += 1
    elif bad == "earlier":
        event["evidence"]["previous"]["year"] -= 1
    elif bad == "new":
        event["evidence"]["report"]["npl_ratio"] = "1"
    elif bad == "industry":
        row["journal"]["industry_changes"].clear()
    elif bad == "proof":
        event["evidence"]["causes"].clear()
    elif bad == "count":
        row["audit"]["review_new_year"] += 1
    elif bad == "log":
        del row["journal"]["industry_changes"]
    with pytest.raises(ValueError):
        j._account(row, period)
