"""Synthetic closes for a commission guard and post-retention cross-asset industry order."""

from collections import Counter
from dataclasses import replace
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from scripts.research import mixed_position_policy as policy
from tests.test_mixed_account_market import B, F, S, session

orders = policy.orders


def pick(s, label):
    return orders.rank.Pick(s, label, D(1), "fund" if s == F else "income")


def apply(
    name, market, holdings, *, symbols=(S,), scale=None, equity=50000, stress=False,
):
    audit = Counter()
    picks = tuple(pick(s, market.industry(s)) for s in symbols)
    snapshot = holdings.copy(), picks, None if scale is None else scale.copy()
    plan = policy.targets(name, picks, scale, market, holdings, D(equity), stress, audit)
    assert snapshot == (holdings, picks, scale)
    return plan, audit


@pytest.mark.parametrize("stress", [False, True])
def test_original_targets_order_and_counter_keys_are_unchanged(stress):
    market = session()
    holdings = {F: 3400, S: 600}
    picks = [pick(s, market.industry(s)) for s in (S, F)]
    scale = {F: D(".8")}
    actual, original = Counter(seed=3), Counter(seed=3)
    baseline = orders.targets(
        market, "blend", picks, holdings, D(50000), stress, original, multipliers=scale,
    )
    result = policy.targets("base", picks, scale, market, holdings, D(50000), stress, actual)
    assert list(result.items()) == list(baseline.items())
    assert dict(actual) == dict(original)
    assert not set(actual)-set(original)
    with pytest.raises(ValueError, match="unexpected"):
        policy.targets("both", picks, scale, market, holdings, D(50000), stress, actual)


@pytest.mark.parametrize("stress", [False, True])
@pytest.mark.parametrize(("s", "price", "capital", "delta", "skip"), [
    (S, "11.11", 40000, 300, True),
    (S, "11.12", 40000, 300, False),
    (F, "33.333", 70000, 100, True),
    (F, "33.334", 70000, 100, False),
])
def test_planned_increment_at_close_not_full_position_or_reserved_price(
    stress, s, price, capital, delta, skip,
):
    market = session(close=D(price) if s == S else D(10))
    if s == F:
        market.batch.funds.bars[F, B].close = D(price)
    held = {s: 100}
    args = dict(symbols=(s,), equity=capital, stress=stress)
    base, _ = apply("base", market, held, **args)
    plan, audit = apply("fee", market, held, **args)
    assert base[s].shares == 100+delta
    assert plan[s] == orders.Target(100 if skip else 100+delta, base[s].weight)
    assert audit["fee_topups"] == 1 and audit["fee_skipped"] == int(skip)
    assert audit["decisions"] == audit["selected"] == 1
    assert market.reservation(s)[0]*delta*D(".0015") > 5
    # 3,333.30 and 3,333.40 have the same rounded impact but different effective commissions.
    for second in (False, True):
        frozen = orders.freeze(
            market, plan, held, {s: D(price)}, D(capital), D(capital)-100*D(price),
            stress, audit, second=second,
        )
        assert [o.quantity for o in frozen] == ([] if skip else [delta])


def test_small_first_buy_odd_balance_reduction_and_full_exit_are_not_filtered():
    m = session()
    initial, audit = apply("fee", m, {}, symbols=(F,), scale={F: D(".1")})
    assert initial[F].shares > 0 and initial[F].weight == D(".0125")
    assert not audit["fee_topups"] and not audit["fee_skipped"]
    keep, audit = apply("fee", m, {S: 415})
    assert keep[S].shares == 415 and audit["fee_skipped"] == 1
    trim, audit = apply("fee", m, {S: 715})
    assert trim[S].shares == 600 and not audit["fee_topups"]
    for plan, qty in ((trim, -115), ({}, -715)):
        action, = orders.freeze(
            m, plan, {S: 715}, {S: D(10)}, D(50000), D(42850), False, Counter(),
        )
        assert action.quantity == qty
    assert not apply("fee", m, {S: 715}, symbols=())[0]


@pytest.mark.parametrize("name", policy.POLICIES)
def test_eligibility_suspension_and_insufficient_room_do_not_force_a_position(name):
    st = session(status="st")
    blocked = session(status="suspended", confirmed=True)
    for market, sellable in ((st, True), (blocked, False)):
        held = {S: 100}
        plan, audit = apply(name, market, held)
        assert not plan and audit["not_buyable"] == 1
        frozen = orders.freeze(market, plan, held, {S: D(10)}, D(50000), D(49000), False, audit)
        assert [o.quantity for o in frozen] == ([-100] if sellable else [])
    assert not apply(name, session(), {}, equity=500)[0]
    assert not apply(name, session(), {}, symbols=())[0]


def synthetic(labels, *, expensive=()):
    names = [f"{600000+i}.SH" for i in range(len(labels))]
    sectors = dict(zip(names, labels, strict=True))
    high = set(expensive)
    market = Row(
        day=B, industry=sectors.__getitem__,
        mark=lambda s: D(100) if s in high else D(10),
        reservation=lambda s: (D(110), D(90)) if s in high else (D(11), D(9)),
    )
    return market, names


def test_rank_retained_first_then_number_each_industry_including_all_funds():
    labels = ["半导体", "bank", "bank", "半导体", "unknown", "unknown", "steel"]
    m, symbols = synthetic(labels)
    tags = dict(zip(symbols, labels, strict=True))
    tags[F] = "半导体"
    m.industry = tags.__getitem__
    queue = tuple(pick(s, tags[s]) for s in (*symbols, F))
    held = {F: 100, symbols[2]: 200}
    first = orders.rank.prioritize("blend", queue, held)
    assert [p.symbol for p in first[:2]] == [symbols[2], F]
    ordered = policy._rounds(m, first)
    # In round two, the semiconductor stock precedes the bank, unlike round one.
    assert [p.symbol for p in ordered] == [
        symbols[2], F, symbols[4], symbols[6], symbols[0], symbols[1], symbols[5], symbols[3],
    ]
    with pytest.raises(ValueError, match="industry"):
        policy._rounds(m, (*first[:-1], replace(first[-1], industry="other")))


def test_industry_policy_counts_one_actual_decision_and_retains_unchanged_risk_caps():
    m, symbols = synthetic("AAAABBCDEF")
    plan, audit = apply("industry", m, {}, symbols=symbols)
    assert list(plan) == [symbols[i] for i in (0, 4, 6, 7, 8, 9, 1, 5)]
    assert audit["industry_reordered"] == audit["industry_targets_changed"] == 1
    assert audit["industry_sectors_before"] == 4 and audit["industry_sectors_after"] == 6
    assert audit["decisions"] == 1 and audit["selected"] == 8
    assert all(t.weight == orders.SEAT for t in plan.values())
    frozen = orders.freeze(m, plan, {}, {}, D(50000), D(50000), False, audit)
    assert len(frozen) == 8 and sum(o.reserve for o in frozen) <= 50000
    assert max(sum(o.reserve for o in frozen if m.industry(o.symbol) == label)
               for label in "ABCDEF") <= 50000*orders.INDUSTRY


def test_rounds_are_numbered_before_any_affordability_filter_or_late_holding_priority():
    m, symbols = synthetic("AABCD", expensive=(S,))
    plan, audit = apply("industry", m, {}, symbols=symbols)
    assert list(plan) == [symbols[i] for i in (2, 3, 4, 1)]
    assert audit["industry_order_only"] == 1 and not audit["industry_targets_changed"]
    assert audit["unaffordable"] == 1
    m, symbols = synthetic("A"*16+"A")
    plan, _ = apply("industry", m, {symbols[-1]: 100}, symbols=symbols)
    assert list(plan) == symbols[:4] and symbols[-1] not in plan


def test_industry_never_reapplies_retention_or_discards_the_etf_multiplier():
    m = session()
    labels = {S: "bank", "600001.SH": "bank", F: m.industry(F)}
    day = Row(
        day=B, industry=labels.__getitem__, mark=lambda s: D(1) if s == F else D(10),
        reservation=lambda s: (D("1.1"), D(".9")) if s == F else (D(11), D(9)),
    )
    plan, _ = apply(
        "industry", day, {S: 100, "600001.SH": 100}, symbols=tuple(labels), scale={F: D(".2")},
    )
    assert list(plan) == [S, F, "600001.SH"] and plan[F].weight == D(".025")
    with pytest.raises(ValueError, match="multiplier"):
        apply("industry", day, {}, symbols=tuple(labels), scale={F: D("1.1")})


def test_cash_reservation_can_shrink_an_accepted_increment_before_the_second_batch():
    # Six omitted positions still tie up cash before their sales settle.
    m, symbols = synthetic("ABCDEFG")
    held = dict.fromkeys(symbols, 790)
    held[S] = 100
    prices = dict.fromkeys(held, D(10))
    cash = D(50000)-sum(prices[s]*n for s, n in held.items())
    assert cash == 1600
    plan, audit = apply("fee", m, held)
    assert plan[S].shares-held[S] == 400 and audit["fee_skipped"] == 0
    first = orders.freeze(m, plan, held, prices, D(50000), cash, False, audit)
    assert [o.quantity for o in first] == [-790]*6+[100]
    assert first[-1].reserve <= cash
    # The guard evaluates a 4,000 yuan target increment, never the later 100-share order.
    next_batch = orders.freeze(
        m, plan, {S: 200}, {S: D(10)}, D(49900), D(47900), False, audit, second=True,
    )
    assert [o.quantity for o in next_batch] == [300] and audit["fee_topups"] == 1


@pytest.mark.parametrize("name", policy.POLICIES)
def test_halted_position_consumes_the_same_industry_limit_even_with_a_fundable_etf(name):
    m = session(status="suspended", confirmed=True)
    m.industries[S] = m.industry(F)
    held = {S: 1997}
    plan, audit = apply(name, m, held, symbols=(S, F), scale={F: D(".8")})
    assert list(plan) == [F] and plan[F].shares >= orders.LOT
    for second in (False, True):
        assert not orders.freeze(
            m, plan, held, {S: D(10)}, D(50000), D(30030), False, audit, second=second,
        )
    assert audit["limited_cash_or_capacity"] == 2
