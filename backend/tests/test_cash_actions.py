"""Synthetic inventory against published terms. No test establishes an actual account credit."""

from dataclasses import replace
from datetime import date
from decimal import Decimal as D

import pytest

from app.backtest.cash_actions import (
    ActionLedger,
    Allocation,
    ShareAction,
    UnresolvedAction,
    resolve,
)

R, E, C, T = map(date.fromisoformat, ("2023-03-16", "2023-03-17", "2023-04-14", "2023-04-19"))
DAYS = (R, E, C, T)
OLD, NEW = "002013.SZ", "600372.SH"
# Representative event sessions only. C is the disclosure open, not the registry date.
EXCHANGE = ShareAction(
    "swap", OLD, "exchange", R, E, E, "1216138339+1216405548", successor=NEW,
    ratio=D("0.6647"), credit_date=C, tradable_date=T, fraction_rule="largest_remainder",
    election="confirmed", election_source="synthetic non-exercise",
)
SPLIT = ShareAction(
    "units", "512480.SH", "split", date(2021, 3, 25), date(2021, 3, 26), date(2021, 3, 17),
    "512480_20210317_1", ratio=D(2), credit_date=date(2021, 3, 29), tradable_date=date(2021, 3, 29),
)
CASH = ShareAction(
    "exit", OLD, "cash_out", R, E, R, "cash-terms", cash_per_share=D("3.465"),
    payment_date=T, election="mandatory",
)


def opening(ledger, day, q, ended=(), pending_tax=()):
    return ledger.open(day, q, ended=ended, pending_tax=pending_tax)


def record(action, quantity, *, bound="strict", prior=0):
    ledger = ActionLedger([action], DAYS, bound=bound)
    q = {OLD: quantity, NEW: prior}
    opening(ledger, R, q)
    assert ledger.close(R, q) == 0
    return ledger, q


def test_split_preserves_total_cost_and_moves_inventory_only_at_valid_open():
    s = SPLIT.symbol
    d, e, c = SPLIT.record_date, SPLIT.effective_date, SPLIT.credit_date
    position = resolve(SPLIT, 300, day=e, cost=D("512.59"))
    assert position.quantity == 600 and position.symbol == s
    assert position.cost == D("512.59") and position.retired_cost == position.cash == 0
    ledger = ActionLedger([SPLIT], (d, e, c))
    q = {s: 100}
    opening(ledger, d, q)
    q[s] += 200  # Record-close holdings, including purchases made today.
    ledger.close(d, q)
    first = opening(ledger, e, q)
    assert first.invalidate == {s} and not first.credited and q[s] == 0
    ledger.close(e, q)
    with pytest.raises(UnresolvedAction, match="mark"):
        ledger.receivables(e, {(s, c): D("0.9")})  # No use of a future resumption price.
    assert ledger.receivables(e, {(s, e): D("0.867")}) == D("520.2")
    assert opening(ledger, c, q).sellable(s, q[s]) == 600
    ledger.close(c, q)
    assert ledger.receivables(c, {}) == 0


@pytest.mark.parametrize(("ratio", "expected"), [(2, 200), (3, 300)])
def test_same_code_conversion_has_no_spurious_gain(ratio, expected):
    action = replace(SPLIT, ratio=D(ratio), credit_date=SPLIT.effective_date)
    item = resolve(action, 100, day=action.effective_date)
    assert item.quantity == expected and item.quantity*(D(6)/ratio) == 100*6


def test_etf_documented_round_up_does_not_invent_cash_or_round_to_a_board_lot():
    e = date(2024, 8, 12)
    action = ShareAction(
        "fold", "512200.SH", "consolidation", date(2024, 8, 9), e, date(2024, 8, 6),
        "512200_20240806_RYUS", ratio=D("0.35806260"), credit_date=e, tradable_date=e,
        fraction_rule="round_up",
    )
    change = resolve(action, 100, day=e, cost=D("44.1"))
    assert change.theoretical == D("35.80626000")
    assert change.quantity == 36 and change.cost == D("44.1")
    assert change.cash == 0 and change.estimated == "strict"
    assert resolve(action, 400, day=e).quantity == 144
    with pytest.raises(UnresolvedAction):
        resolve(action, 100, day=e, allocation=Allocation("fold", 100, 35, e, "conflict"))
    with pytest.raises(UnresolvedAction):
        resolve(replace(action, fraction_rule="confirm"), 100, day=e, bound="ceil")


@pytest.mark.parametrize(("ratio", "held", "credited"), [
    ("0.62", 100, 62), ("1.2110", 1000, 1211), ("4.4337", 10000, 44337),
])
def test_exact_exchange_ratio_uses_account_total_and_distinct_successor(ratio, held, credited):
    action = replace(EXCHANGE, ratio=D(ratio))
    item = resolve(action, held, day=E, cost=D(5000))
    assert (item.symbol, item.eligible, item.quantity) == (NEW, held, credited)
    assert item.cost == 5000 and item.retired_cost == item.cash == 0


def test_non_integral_exchange_requires_account_confirmation_or_explicit_separate_bounds():
    with pytest.raises(UnresolvedAction, match="fractional"):
        resolve(EXCHANGE, 100, day=E)
    for bound, qty in [("floor", 66), ("ceil", 67)]:
        item = resolve(EXCHANGE, 100, day=E, bound=bound)
        assert item.quantity == qty and item.estimated == bound
    info = Allocation("swap", 100, 66, E, "synthetic credit")
    result = resolve(EXCHANGE, 100, day=E, allocation=info)
    assert result.quantity == 66 and result.estimated == "strict"
    assert result.evidence == info.source
    for invalid in [
        replace(info, eligible=200), replace(info, quantity=68), replace(info, known_date=C),
        replace(info, event_id="other"), replace(info, source=" "),
    ]:
        with pytest.raises(UnresolvedAction, match="allocation"):
            resolve(EXCHANGE, 100, day=E, allocation=invalid)
    with pytest.raises(UnresolvedAction):
        resolve(EXCHANGE, 100, day=E, allocation=info, bound="floor")


def test_exchange_replaces_only_old_units_and_delays_only_the_new_lot():
    ledger, q = record(EXCHANGE, 10_000, prior=200)
    step = opening(ledger, E, q, ended={OLD})
    assert q == {OLD: 0, NEW: 200}
    assert step.converted[0].quantity == 6647 and not step.credited
    orders = {OLD: 1, NEW: 2, "unrelated": 3}
    retry, deferred = {OLD: 4}, {NEW: 5}
    step.cancel_stale(orders, retry, deferred)
    assert orders == {"unrelated": 3} and not retry and not deferred
    assert step.sellable(NEW, q[NEW]) == 200
    ledger.close(E, q)
    assert ledger.receivables(E, {(NEW, E): D("8.50")}) == 6647*D("8.50")
    step = opening(ledger, C, q)
    assert step.credited and q[NEW] == 6847 and step.sellable(NEW, q[NEW]) == 200
    with pytest.raises(UnresolvedAction, match="premature"):
        ledger.close(C, {NEW: 6600})
    q[NEW] -= 200
    ledger.close(C, q)
    assert ledger.receivables(C, {}) == 0
    assert opening(ledger, T, q).sellable(NEW, q[NEW]) == 6647
    ledger.close(T, q)
    assert ledger.receivables(T, {}) == 0


def test_control_change_does_not_cancel_or_convert_a_listed_subsidiary():
    same = ShareAction("control", OLD, "control_change", R, E, R, "change in control")
    item = resolve(same, 150, day=E, cost=D("99"))
    assert item.symbol == OLD and item.quantity == 150 and item.cost == D("99")
    ledger, q = record(same, 150)
    assert not opening(ledger, E, q).invalidate
    assert q[OLD] == 150 and ledger.close(E, q) == 0
    with pytest.raises(UnresolvedAction, match="ended"):
        opening(ledger, C, q, ended={OLD})
    assert q[OLD] == 150


def test_cash_buyout_is_a_receivable_until_payment_and_never_a_fictitious_trade():
    item = resolve(CASH, 101, day=E, cost=D("355"))
    assert item.symbol is None and item.quantity == 0 and item.cash == D("349.97")
    assert item.retired_cost == 355 and item.cost == 0
    ledger, q = record(CASH, 101)
    opening(ledger, E, q, ended={OLD})
    assert not q[OLD] and ledger.close(E, q) == 0
    assert ledger.receivables(E, {}) == D("349.97")
    opening(ledger, C, q)
    assert ledger.close(C, q) == 0 and ledger.receivables(C, {}) == D("349.97")
    opening(ledger, T, q)
    assert ledger.close(T, q) == D("349.97") and ledger.receivables(T, {}) == 0
    with pytest.raises(ValueError, match="repeated"):
        ledger.close(T, q)


def test_mixed_cash_and_shares_do_not_double_count_basis_or_total_value():
    mixed = replace(EXCHANGE, cash_per_share=D("0.1"), payment_date=T)
    with pytest.raises(UnresolvedAction, match="cost"):
        resolve(mixed, 10_000, day=E, cost=D(30_000))
    item = resolve(mixed, 10_000, day=E, cost=D(30_000), cash_basis=D("800"))
    assert item.cost == 29200 and item.retired_cost == 800 and item.cash == 1000
    ledger, q = record(mixed, 10_000)
    opening(ledger, E, q)
    ledger.close(E, q)
    assert ledger.receivables(E, {(NEW, E): D(4)}) == 6647*4+1000
    opening(ledger, C, q)
    ledger.close(C, q)
    assert ledger.receivables(C, {}) == 1000 and q[NEW] == 6647
    opening(ledger, T, q)
    assert ledger.close(T, q) == 1000 and ledger.receivables(T, {}) == 0


@pytest.mark.parametrize("changes", [
    dict(election="unknown"), dict(election_source=None), dict(known_date=C),
])
def test_unknown_election_and_late_terms_block_before_mutation(changes):
    ledger, q = record(replace(EXCHANGE, **changes), 10_000)
    with pytest.raises(UnresolvedAction):
        opening(ledger, E, q)
    assert q == {OLD: 10_000, NEW: 0}


def test_unresolved_tax_and_duplicate_phases_cannot_erase_or_inflate_inventory():
    ledger, q = record(EXCHANGE, 10_000)
    with pytest.raises(UnresolvedAction, match="tax"):
        opening(ledger, E, q, pending_tax={OLD})
    assert q[OLD] == 10_000
    with pytest.raises(ValueError, match="skipped"):
        opening(ledger, C, q)
    opening(ledger, E, q)
    ledger.close(E, q)
    opening(ledger, C, q)
    with pytest.raises(ValueError, match="repeated"):
        opening(ledger, C, q)
    assert q[NEW] == 6647
    with pytest.raises(UnresolvedAction, match="reopened"):
        ledger.close(C, {OLD: 100, NEW: 6647})


def test_block_is_atomic_across_all_names_and_missing_eligibility_cannot_be_inferred():
    ledger, q = record(EXCHANGE, 10_000)
    q["unexpected"] = 50
    with pytest.raises(UnresolvedAction, match="ended"):
        opening(ledger, E, q, ended={OLD, "unexpected"})
    assert q == {OLD: 10_000, NEW: 0, "unexpected": 50}
    q[OLD] -= 100
    with pytest.raises(UnresolvedAction, match="changed"):
        opening(ledger, E, q)
    assert q[OLD] == 9900


def test_unchanged_record_balance_required_every_close_including_truncated_windows():
    action = replace(EXCHANGE, effective_date=C)
    for days in (DAYS, DAYS[:2]):
        ledger = ActionLedger([action], days)
        q = {OLD: 10_000}
        opening(ledger, R, q)
        ledger.close(R, q)
        opening(ledger, E, q)
        with pytest.raises(UnresolvedAction, match="between record"):
            ledger.close(E, {OLD: 0})  # Even buying it back by C could not cure this.
        assert ledger.close(E, q) == 0


def test_prior_delivery_cannot_increase_another_events_pending_record_balance():
    later = replace(
        EXCHANGE, event_id="second", symbol=NEW, successor="600888.SH", record_date=E,
        effective_date=T, credit_date=T,
    )
    ledger = ActionLedger([EXCHANGE, later], DAYS)
    q = {OLD: 10_000}
    opening(ledger, R, q)
    ledger.close(R, q)
    opening(ledger, E, q)
    ledger.close(E, q)
    with pytest.raises(UnresolvedAction, match="overlaps"):
        opening(ledger, C, q)
    assert q.get(NEW, 0) == 0


def test_calendar_and_event_overlap_are_checked():
    with pytest.raises(ValueError, match="duplicate"):
        ActionLedger([EXCHANGE, EXCHANGE], DAYS)
    with pytest.raises(ValueError, match="session"):
        ActionLedger([EXCHANGE], [R, E, T])
    other = replace(EXCHANGE, event_id="other", symbol=NEW, successor="600111.SH")
    ledger = ActionLedger([EXCHANGE, other], DAYS)
    q = {OLD: 10_000, NEW: 10_000}
    opening(ledger, R, q)
    ledger.close(R, q)
    with pytest.raises(UnresolvedAction, match="overlapping"):
        opening(ledger, E, q)
    assert q == {OLD: 10_000, NEW: 10_000}


@pytest.mark.parametrize("fields", [
    dict(ratio=D("NaN")), dict(ratio=D("-1")), dict(ratio=0.7), dict(credit_date=None),
    dict(tradable_date=E), dict(credit_date=R), dict(source="  "), dict(successor=OLD),
    dict(kind="delisted"), dict(payment_date=T), dict(cash_per_share=D(1)),
    dict(effective_date=R), dict(kind="split", successor=None),
])
def test_invalid_terms_do_not_create_a_writeoff(fields):
    with pytest.raises(ValueError):
        replace(EXCHANGE, **fields)


@pytest.mark.parametrize("invalid", [-1, 0.3, True, D("NaN"), None])
def test_inventory_requires_nonnegative_whole_units(invalid):
    with pytest.raises(ValueError):
        resolve(EXCHANGE, invalid, day=E)
