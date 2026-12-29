from dataclasses import replace
from decimal import Decimal as D
from types import MappingProxyType

import pytest

from scripts.research import mixed_policy_book as policy
from tests.test_mixed_cash_account import DAYS, PICKS, F, S, environment
from tests.test_replay_mixed_followups import inputs


def signal(d, up=10, prior=4):
    return policy.timing.Signal(d, 10, up, up, 10, prior, up)


def menu(d, up=10, prior=4, holdings=True):
    picks = tuple(PICKS) if holdings else ()
    choice = policy.prior.second.Choices(picks, {F: D(".8")} if holdings else {})
    return policy.Menu(signal(d, up, prior), choice)


def launch(name, *, scenario="huaxin", interval=60, offset=0, up=0, prior=10):
    env = environment(ex=19)
    config = policy.ledger.Setup(name, interval, offset, False, False)
    book = policy.BOOKS[scenario](config, env.funds, trace=True)
    for i, d in enumerate(DAYS):
        value = menu(d, up, prior) if i == offset+20 else menu(d)
        book.step(env.day(d), {name: value})
    return book, book.outcome(DAYS)


def test_named_decisions_preserve_funds_and_frozen_account():
    rows, ids, funds, orig = inputs()
    alternate = MappingProxyType({
        "inc_round": (replace(orig["income"][0], source="inc_round"),), "steady": (),
    })
    close = policy.panel.Close(MappingProxyType(orig), alternate, signal(DAYS[0]))
    selected = policy.queues(rows, ids, funds, close)
    reference = policy.prior.queues(rows, ids, funds, orig)
    assert tuple(selected) == policy.NAMES and len(policy.NAMES) == 13
    assert selected["old"].choice == reference["old"]
    assert selected["inc_combo"].choice == reference["inc_combo"]
    for name, spec in policy.POLICIES.items():
        entry = selected[name]
        assert entry.signal == close.signal
        if name == "old":
            continue
        assert entry.choice.multipliers == reference["inc_combo"].multipliers
        assert entry.choice.picks[-1].symbol == F
        assert len(entry.choice.picks) == (1 if spec.stock == "steady" else 2)


def test_scaling_is_cumulative_with_original_etf_risk_budget():
    base = menu(DAYS[0]).choice
    assert policy.scaled(base, D(1)) is base
    assert policy.scaled(base, D(0)).picks == ()
    smaller = policy.scaled(base, D(".3"))
    assert smaller.multipliers == {S: D(".3"), F: D(".24")}
    assert base.multipliers == {F: D(".8")}
    for invalid in (D("-1"), D("1.01"), D("NaN"), 1.0, True):
        with pytest.raises(ValueError):
            policy.scaled(base, invalid)


@pytest.mark.parametrize("scenario", ["legacy", "huaxin"])
def test_turn_and_base_have_identical_orders_on_twenty_day_clock(scenario):
    _, row = launch("turn", scenario=scenario, interval=20)
    _, base = launch("inc_combo", scenario=scenario, interval=20)
    assert dict(row, name="inc_combo") == base


def test_dynamic_zero_means_an_exit_not_no_decision():
    book, result = launch("breadth")
    assert result["trades"] == 4 and not book.holdings
    assert book.rights_prefix()["numerator"] == 0
    assert result["audit"]["decisions"] == result["audit"]["interim_zero"] == 1
    assert result["audit"]["interim_decisions"] == 1
    assert result["fees"]["commission"] == 3
    assert result["final"] == result["cash"] == 50000+result["stock_pnl"]+result["fund_pnl"]
    assert result["holdings_sha256"] == policy.digest([])
    assert all(t[1] > t[0] for t in book.fills)


def test_signal_alignment_offset_and_pre_event_memory_are_checked():
    _, ordinary = launch("inc_combo")
    assert ordinary["trades"] == 2
    delayed, r = launch("turn", offset=2, up=7, prior=4)
    assert r["audit"]["interim_turn_up"] == 1 and r["first_signal"] == DAYS[2]
    assert delayed.rights_prefix()["reason"] == "turn_up"
    late, r = launch("turn", offset=6)
    assert late.rights_prefix()["reason"] == "scheduled" and not r["audit"]["interim_decisions"]
    with pytest.raises(ValueError, match="date mismatch"):
        late.decision(environment().day(DAYS[-1]), {"turn": menu(DAYS[0])}, D(50000))


def test_two_contracts_change_cash_without_fabricating_a_change_in_fill_identity():
    old, a = launch("inc_combo", scenario="legacy")
    new, b = launch("inc_combo")
    assert a["execution_sha256"] == b["execution_sha256"]
    assert a["holdings_sha256"] == b["holdings_sha256"]
    assert a["fills_sha256"] != b["fills_sha256"]
    assert a["fees"]["commission"]-b["fees"]["commission"] == D("8.5")
    assert b["final"]-a["final"] == D("8.5")
    assert old.rights_prefix() is new.rights_prefix() is None


@pytest.mark.parametrize("name", policy.NAMES)
def test_no_automatic_price_barrier_anywhere(name):
    book, _ = launch(name)
    assert not hasattr(book, "_watch")
    assert all(row[0] in (DAYS[0], DAYS[1], DAYS[20], DAYS[21]) for row in book.fills)
