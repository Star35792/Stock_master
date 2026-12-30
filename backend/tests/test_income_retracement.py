"""Synthetic closes, H shortlists and complete stock-account executions."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D, localcontext
from types import SimpleNamespace as Row

import pytest

from app.factors.price_volume_structure import Structure
from scripts.research import income_contributions, income_retracement as rule, income_turnover
from scripts.research.mixed_candidate_queue import Pick
from tests.test_income_holdings import DAYS, SYMBOLS, S, _book, audit
from tests.test_income_risk import _Close
from tests.test_price_volume_structure import read, sample

T, U, V = SYMBOLS[1:4]
NEUTRAL = Structure(D(".12"), D(".05"), D(".5"), D(".5"), False, False, False, False)
PULL = replace(NEUTRAL, quiet_pullback=True)
RETEST = replace(NEUTRAL, breakout_retest_5=True)
BREAK = replace(NEUTRAL, volume_breakout_20=True, signed_r2_20=D("-.02"))
SELL = replace(
    NEUTRAL,
    high_volume_stall=True,
    signed_r2_20=D("-.01"),
    trend_deviation_20=D("-.0000000001"),
    close_location=D(".3333333333"),
)


def test_queues_preserve_h_order_match_counts_and_ignore_unsupported_signals():
    names = (T, S, U, V, *SYMBOLS[4:])
    original = tuple(Pick(s, "industry", None, "income") for s in names)
    values = (
        None,
        NEUTRAL,
        BREAK,
        replace(PULL, signed_r2_20=D()),
        RETEST,
        PULL,
        replace(PULL, breakout_retest_5=True),
        replace(RETEST, signed_r2_20=D(-1)),
    )
    rows = dict(zip(names, values, strict=True))
    rows["600099.SH"] = PULL
    groups = rule.queues({"income": original}, rows)
    assert tuple(groups) == rule.ENTRY
    assert groups[rule.PULLBACK] == original[4:7]
    assert groups[rule.WINDOW] == original[1:]
    assert groups[rule.MATCHED] == original[1:4]
    assert groups[rule.BREAKOUT] == (original[2],)
    assert not any(rule.queues({"income": ()}, rows).values())


def test_existing_factor_supplies_a_real_pullback_and_a_confirmed_stall():
    rising, falling = [], []
    for i, bar in enumerate(sample()):
        rising.append(replace(bar, high=D(101 + i), low=D(99 + i), close=D(100 + i)))
        falling.append(replace(bar, high=D(131 - i), low=D(129 - i), close=D(130 - i)))
    rising[-1] = replace(rising[-1], low=D(122), close=D(123), volume=D(70))
    falling[-1] = replace(falling[-1], high=D(104), low=D(99), close=D(100), volume=D(200))
    pick = Pick(rising[-1].symbol, "industry", None, "income")
    groups = rule.queues({"income": (pick,)}, {pick.symbol: read(rising)})
    assert groups[rule.PULLBACK] == (pick,) and not groups[rule.BREAKOUT]
    stall = read(falling)
    assert stall.high_volume_stall and rule._confirmed(stall)


def test_an_unknown_panel_symbol_is_distinct_from_an_explicit_gap():
    pick = Pick(S, "industry", None, "income")
    assert not any(rule.queues({"income": (pick,)}, {S: None}).values())
    for row in ({}, {S: object()}):
        with pytest.raises(ValueError, match="structure"):
            rule.queues({"income": (pick,)}, row)
    for items in ((pick, pick), (replace(pick, source="value"),)):
        with pytest.raises(ValueError, match="shortlist"):
            rule.queues({"income": items}, {S: NEUTRAL})
    with pytest.raises(ValueError, match="unknown"):
        rule.policy("exit_daily")


def _run(
    name, updates, *, picks=None, end=7, offset=0, blocked=None, stress=False, supplemental=False
):
    book, batch = _book(name=name, offset=offset, stress=stress, supplemental=supplemental)
    if name in rule.ARMS:
        book.active = rule.policy(name)
    if name in rule.EXIT:
        book.stocks = income_turnover.Ledger(supplemental=supplemental)
    if blocked != "action":
        batch.inputs.events.clear()
    if blocked == "lower":
        batch.inputs.quotes[S, DAYS[2]].open = D(9)
    if blocked == "upper":
        batch.inputs.quotes[S, DAYS[3]].open = D(11)
    tracked = set()
    for i, day in enumerate(DAYS[:end]):
        candidates = (S,) if picks is None else picks.get(i, ())
        tracked.update(candidates)
        rows = {s: updates.get(i, {}).get(s) for s in tracked}
        market = batch.day(day)
        if i == 1 and blocked == "defer":
            market._limits[S] = None, None
        stamp = day + timedelta(days=1) if blocked == "future" else day
        menu = Row(
            day=day, close=_Close(market, candidates, {}), structure=Row(day=stamp, rows=rows)
        )
        book.step(market, {name: menu})
        assert book.failure is None
    row = book.outcome(DAYS[:end])
    ledger = income_turnover if name in rule.EXIT else income_contributions
    ledger.by_symbol(book, row)
    parsed = audit.base.report._values(audit.base.encoded(row), end - 1)
    assert parsed["exit_fills"] == book.audit["exit_fills"]
    return book, row


@pytest.mark.parametrize(
    "name,chosen",
    [
        (rule.PULLBACK, [U]),
        (rule.WINDOW, [T, U, V]),
        (rule.MATCHED, [T]),
        (rule.BREAKOUT, [V]),
    ],
)
def test_entry_screens_only_apply_to_vacancies_and_never_issue_sales(name, chosen):
    updates = {
        0: {S: PULL},
        1: {S: None, T: NEUTRAL, U: RETEST, V: BREAK},
        2: {s: SELL for s in SYMBOLS},
    }
    book, row = _run(name, updates, picks={0: (S,), 1: (S, T, U, V)}, offset=1)
    assert list(book.holdings) == chosen
    assert all(entry[:2] == (DAYS[1], DAYS[2]) for entry in row["journal"]["entries"])
    assert not row["journal"]["exits"] and row["trades"] == len(chosen)


def test_matching_happens_before_removing_a_stock_already_held():
    choices = dict(updates={0: {S: PULL}, 1: {S: NEUTRAL, T: PULL}}, picks={0: (S,), 1: (S, T)})
    matched, _ = _run(rule.MATCHED, **choices)
    main, _ = _run(rule.PULLBACK, **choices)
    assert list(matched.holdings) == [S] and list(main.holdings) == [S, T]


@pytest.mark.parametrize(
    "changes,confirmed,stall",
    [
        ({}, True, True),
        (dict(close_location=D(".3333333334")), False, True),
        (dict(signed_r2_20=D("-0.0000000000")), False, True),
        (dict(trend_deviation_20=D(0)), False, True),
        (dict(high_volume_stall=False), False, False),
        (dict(range_ratio_10_20=D(0)), True, True),
    ],
)
def test_sale_uses_the_fixed_point_outputs_and_no_extra_range_filter(changes, confirmed, stall):
    item = replace(SELL, **changes)
    with localcontext(prec=3):
        if stall:
            assert rule._confirmed(item) == confirmed
    for name, expected in ((rule.SELL, confirmed), (rule.STALL, stall)):
        _, row = _run(name, {1: {S: item}}, picks={0: (S,)})
        events = row["journal"]["exits"]
        assert len(events) == int(expected)
        if expected:
            evidence = events[0]["evidence"]
            assert evidence["high_volume_stall"] and "range_ratio_10_20" not in evidence
            assert ("signed_r2_20" in evidence) == (name == rule.SELL)


@pytest.mark.parametrize("name", rule.EXIT)
def test_opening_fill_is_eligible_at_its_close_and_each_reentry_requires_a_fresh_fill(name):
    _, row = _run(name, {1: {S: SELL}, 3: {S: SELL}})
    events = row["journal"]["exits"]
    assert [e["signal"] for e in events] == [DAYS[1], DAYS[3]]
    assert [e["filled"][0] for e in events] == [DAYS[2], DAYS[4]]
    assert [entry[:2] for entry in row["journal"]["entries"]] == [
        (DAYS[0], DAYS[1]),
        (DAYS[2], DAYS[3]),
        (DAYS[4], DAYS[5]),
    ]
    a = row["audit"]
    assert a["structure_reentries"] == a["structure_stalls"] == a["exit_fills"] == 2


@pytest.mark.parametrize("name", rule.EXIT)
def test_missing_observation_and_rank_loss_do_not_exit_or_reuse_the_purchase_signal(name):
    choices = dict(updates={0: {S: SELL}}, picks={0: (S,)})
    _, row = _run(name, **choices)
    _, h = _run("exit_daily", **choices)
    assert row["path_sha256"] == h["path_sha256"] and not row["journal"]["exits"]
    assert row["audit"]["structure_missing"] == len(DAYS[:7]) - 1


@pytest.mark.parametrize("blocked", ["lower", "defer"])
def test_two_sales_off_the_queue_are_independent_and_persist_without_new_evidence(blocked):
    _, row = _run(rule.SELL, {1: {S: SELL, T: SELL}}, picks={0: (S, T)}, blocked=blocked)
    first, second = row["journal"]["exits"]
    assert first["signal"] == second["signal"] == DAYS[1]
    assert first["filled"][0] == DAYS[3] and second["filled"][0] == DAYS[2]
    assert first["deferred"] == ([DAYS[1]] if blocked == "defer" else [])
    assert row["audit"]["exit_orders"] == (2 if blocked == "defer" else 3)
    assert row["audit"]["exit_rejects"] == int(blocked == "lower")
    assert not row["audit"]["structure_reentries"]


def test_an_unfilled_sale_and_a_rejected_or_pending_repurchase_are_not_fills():
    book, row = _run(rule.SELL, {1: {S: SELL}}, end=2)
    assert S in book.holdings and row["audit"]["exit_pending"] == 1
    assert not row["journal"]["exits"][0]["filled"]
    book, row = _run(rule.SELL, {1: {S: SELL}}, end=4, blocked="upper")
    assert not book.holdings and row["pending"] == row["audit"]["reject_limit_up"] == 1
    assert row["audit"]["exit_fills"] == 1 and not row["audit"]["structure_reentries"]


@pytest.mark.parametrize("stress", [True, False])
@pytest.mark.parametrize("supplemental", [True, False])
def test_ex_date_rejection_carries_the_sale_and_charges_actual_fifo_tax(stress, supplemental):
    _, row = _run(
        rule.SELL, {3: {S: SELL}}, blocked="action", stress=stress, supplemental=supplemental
    )
    (event,) = row["journal"]["exits"]
    assert event["orders"][0][-1] == "action_or_halt" and event["filled"][0] == DAYS[5]
    assert row["stock_gross"] == D(50) and row["tax"] == D(10)
    assert row["final"] == D(50040) - row["friction"]


@pytest.mark.parametrize("name", (rule.PULLBACK, rule.SELL))
def test_future_close_is_never_visible(name):
    with pytest.raises(ValueError, match="structure close"):
        _run(name, {}, blocked="future")
