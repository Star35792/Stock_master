"""Synthetic H books and opportunity decisions under the personal fee schedule."""

from decimal import Decimal as D

import pytest

from scripts.research import income_opportunity as rule, income_turnover, lake_replay_audit as audit
from tests.test_pure_peer_switch import BACKUP, DAYS, NEW, OLD, SYMBOLS, _sample

SECOND = SYMBOLS[1]


def _queue(batch, menus, day, names):
    close = menus[day].close
    close["income"] = tuple(
        rule.peers.orders.rank.Pick(s, batch.inputs.industries[day][s], D(1), "income")
        for s in names
    )


def _case(momentum=D(0)):
    batch, menus = _sample()
    for d in DAYS:
        close = menus[d].close
        close.trends = {OLD: (None, momentum)}
        close.watch[BACKUP].annual_cash = (D(1),) * 3
    return batch, menus


def _run(case, name=rule.NAME, *, end=8, stress=False, supplemental=False):
    batch, menus = case
    setup = audit.study.ledger.Setup(name, 60, 0, supplemental, stress)
    book = audit.AuditedBook(setup, batch.funds, trace=True)
    book.active = rule.policy(name)
    book.stocks = income_turnover.Ledger(supplemental=supplemental)
    for d in DAYS[:end]:
        book.step(batch.day(d), {name: menus[d]})
        assert book.failure is None
    row = book.outcome(DAYS[:end])
    assert (
        audit.base.report._values(audit.base.encoded(row), end - 1)["exit_fills"]
        == (row["audit"]["exit_fills"])
    )
    income_turnover.by_symbol(book, row)
    return book, row


@pytest.mark.parametrize("name", rule.ARMS)
@pytest.mark.parametrize("stress", [False, True])
@pytest.mark.parametrize("supplemental", [False, True])
def test_cross_industry_three_year_average_after_friction_and_later_actual_h_purchase(
    name,
    stress,
    supplemental,
):
    batch, menus = _case()
    for day in DAYS[1:]:
        batch.inputs.industries[day][NEW] = "other"
        _queue(batch, menus, day, (NEW,))
        candidate = menus[day].close.watch[NEW]
        candidate.industry = "other"
        # The peer rule would reject both the first cash year and the lower liquidity.
        candidate.annual_cash = D(".01"), D(".60"), D(".50")
        candidate.liquidity = D(".20")
    book, row = _run((batch, menus), name, stress=stress, supplemental=supplemental)
    (event,) = row["journal"]["exits"]
    evidence = event["evidence"]
    assert event["symbol"] == OLD and event["signal"] == DAYS[1]
    assert evidence["momentum_60"] == 0 and evidence["rank"] == 1
    assert evidence["equity"] == book.equity[1]
    assert evidence["room"] == book.equity[1] * D(".125")
    assert evidence["held"] == evidence["preview_quantity"] == 500
    assert evidence["quantity"] == 400 and evidence["reserve"] <= evidence["sale_net"]
    assert evidence["total_cost"] == evidence["sell_cost"] + evidence["buy_cost"]
    assert evidence["advantage_3x"] == 400 * D("1.11") - 500 * D(".30") - 3 * evidence["total_cost"]
    # An unforeseen ex-date rejects the first sale. Actual sale taxes differ from the estimate.
    assert event["orders"][0][-1] == "action_or_halt"
    assert row["audit"]["exit_rejects"] == 1 and event["filled"] == (DAYS[3], D(10))
    assert evidence["latent_tax"] == 0 and row["tax"] == 20
    assert event["replacement"] == dict(
        status="target",
        signal=DAYS[3],
        day=DAYS[4],
        symbol=NEW,
        quantity=500,
        rejects=0,
        pending=None,
    )
    assert row["audit"]["opportunity_target"] == 1
    assert book.holdings[NEW] == 500 and OLD not in book.holdings
    assert [f[1] for f in book.fills[8:]] == DAYS[3:5]


@pytest.mark.parametrize("name", rule.ARMS)
@pytest.mark.parametrize("momentum", [None, D("0.001"), D("-0.001")])
def test_matched_trend_coverage_and_only_e_requires_nonpositive_momentum(name, momentum):
    _, row = _run(_case(momentum), name)
    expected = momentum is not None and (name == rule.CONTROL or momentum <= 0)
    assert bool(row["journal"]["exits"]) == expected


@pytest.mark.parametrize("problem", ["cash", "volatility", "missing", "missing_volatility"])
def test_no_search_for_better_economics_after_first_feasible_offer(problem):
    batch, menus = _case()
    _queue(batch, menus, DAYS[1], (NEW, BACKUP))
    candidate = menus[DAYS[1]].close.watch[NEW]
    if problem == "cash":
        candidate.annual_cash = (D(".01"),) * 3
    elif problem == "volatility":
        candidate.volatility = D(".0501")
    elif problem == "missing":
        candidate.annual_cash = None
    else:
        candidate.volatility = None
    _, row = _run((batch, menus), end=2)
    assert not row["journal"]["exits"]


def test_first_mechanically_viable_may_not_be_h_first_with_available_cash():
    batch, menus = _case()
    _queue(batch, menus, DAYS[1], (NEW, BACKUP))
    # NEW's one lot costs more than the net sale. H could still fund it using idle cash.
    batch.inputs.quotes[NEW, DAYS[1]].close = D("45")
    _, row = _run((batch, menus), end=2)
    assert not row["journal"]["exits"] and row["audit"]["opportunity_different_preview"] == 1
    # If entirely unbuyable, H would also continue to BACKUP.
    batch.policy.status[NEW, DAYS[1]] = "st"
    _, row = _run((batch, menus), end=2)
    (event,) = row["journal"]["exits"]
    assert event["evidence"]["candidate"] == BACKUP and event["evidence"]["rank"] == 2


def test_preview_rejects_immediate_same_name_replacement_for_positive_trend_control():
    batch, menus = _case(D(".01"))
    _queue(batch, menus, DAYS[1], (OLD, NEW))
    _, row = _run((batch, menus), rule.CONTROL, end=2)
    assert not row["journal"]["exits"] and row["audit"]["opportunity_different_preview"] == 1


def test_second_name_is_not_even_quoted_after_first_feasible_fails_volatility():
    batch, menus = _case(D(".01"))
    book, _ = _run((batch, menus), end=2)
    day = DAYS[1]
    market, menu = batch.day(day), menus[day]
    _queue(batch, menus, day, (NEW, BACKUP))
    menu.close.trends[OLD] = (None, D(0))
    menu.close.watch[NEW].volatility = D(".08")
    original = market.reservation

    def check(symbol):
        assert symbol != BACKUP
        return original(symbol)

    market.reservation = check
    assert rule._choice(book, market, menu, book.equity[-1], set(), control=False) is None


@pytest.mark.parametrize("second_cash,chosen", [(".1", OLD), (".05", SECOND)])
def test_largest_advantage_then_old_symbol_not_multiple_sales(second_cash, chosen):
    batch, menus = _case()
    close = menus[DAYS[1]].close
    close.trends[SECOND] = (None, D(-1))
    close.watch[SECOND].annual_cash = (D(second_cash),) * 3
    _, row = _run((batch, menus), end=2)
    (event,) = row["journal"]["exits"]
    assert event["symbol"] == chosen and row["audit"]["opportunity_qualified"] == 2
    assert row["audit"]["exit_pending"] == 1 and "replacement" not in event


def test_industry_room_releases_only_the_old_position_at_current_equity():
    batch, menus = _case()
    for s in SYMBOLS[1:4]:
        batch.inputs.industries[DAYS[1]][s] = batch.inputs.industries[DAYS[1]][NEW]
    book, row = _run((batch, menus), end=2)
    evidence = row["journal"]["exits"][0]["evidence"]
    assert evidence["room"] == book.equity[1] * D(".40") - 15000
    assert evidence["quantity"] == evidence["preview_quantity"] == 400


def test_old_tax_lots_reduce_the_budget_and_enter_the_advantage_once():
    batch, menus = _case()
    _queue(batch, menus, DAYS[1], ())
    _, row = _run((batch, menus), end=5)
    (event,) = row["journal"]["exits"]
    terms = event["evidence"]
    assert event["signal"] == DAYS[3] and terms["latent_tax"] == row["tax"] == 20
    assert terms["sale_net"] == D("4489.95") - 20
    assert terms["total_cost"] == terms["buy_cost"] + terms["sell_cost"] + 20
    assert terms["advantage_3x"] == 3 * (400 * D(".6") - 500 * D(".1") - terms["total_cost"])


def test_actual_h_rebuy_cannot_repeat_the_pair_or_skip_to_next_name():
    batch, menus = _case()
    _queue(batch, menus, DAYS[3], (OLD,))
    for d in DAYS[4:]:
        _queue(batch, menus, d, (NEW, BACKUP))
    _, row = _run((batch, menus))
    (event,) = row["journal"]["exits"]
    assert event["replacement"]["status"] == "same"
    assert row["audit"]["opportunity_same"] == row["audit"]["opportunity_reentries"] == 1
    assert row["audit"]["opportunity_repeated"] == 4


def test_reverse_pair_is_also_consumed():
    batch, menus = _case()
    for d in DAYS[4:]:
        _queue(batch, menus, d, (OLD,))
        menus[d].close.trends = {NEW: (None, D(0))}
        menus[d].close.watch[NEW].annual_cash = (D(".10"),) * 3
        menus[d].close.watch[OLD].annual_cash = (D(".60"),) * 3
    _, row = _run((batch, menus))
    assert len(row["journal"]["exits"]) == 1 and row["audit"]["opportunity_repeated"] == 4


@pytest.mark.parametrize("end,expected", [(4, "unfilled"), (5, "unfilled"), (6, "other")])
def test_actual_replacement_rejects_pending_and_different_fill(end, expected):
    batch, menus = _case()
    batch.inputs.quotes[NEW, DAYS[4]].open = D(11)
    _queue(batch, menus, DAYS[4], (BACKUP,))
    _, row = _run((batch, menus), end=end)
    detail = row["journal"]["exits"][0]["replacement"]
    assert detail["status"] == expected and detail["rejects"] == int(end >= 5)
    assert row["audit"]["opportunity_pending"] == int(end <= 5)
    if end == 6:
        assert detail["symbol"] == BACKUP and detail["pending"] is None
    else:
        assert detail["pending"][1] == (NEW if end == 4 else BACKUP)


def test_strict_cost_boundary_and_no_bare_momentum_exit():
    terms = dict(original_volatility=D(".1"), replacement_volatility=D(".1"))
    offer = dict(quality=terms, total_cost=D(2))
    terms["differences"] = D(-3), D(5), D(4)
    assert rule._advantage(offer) == "cash_below_cost"
    terms["differences"] = D(-3), D(5), D("4.000001")
    assert rule._advantage(offer) == D(".000001")
    with pytest.raises(ValueError, match="policy"):
        rule.policy("exit_daily")


def test_vacancy_without_an_order_and_initial_partial_book_are_not_replacement_fills():
    batch, menus = _case()
    for day in DAYS[3:]:
        _queue(batch, menus, day, ())
    _, row = _run((batch, menus))
    assert row["audit"]["opportunity_unfilled"] == 1
    assert not row["audit"]["opportunity_orders"] and row["pending"] == 0
    batch, menus = _case()
    batch.inputs.quotes[SECOND, DAYS[1]].open = D(11)
    book, row = _run((batch, menus), end=2)
    assert len(book.holdings) == 7 and not row["journal"]["exits"]
    assert not row["audit"]["opportunity_full_closes"]
    assert any(order.symbol == NEW for order in book.pending)


@pytest.mark.parametrize("stress", [False, True])
def test_lot_shortcut_matches_full_offer_walk_with_different_limits_and_sector_room(stress):
    batch, menus = _case(D(".01"))
    book, _ = _run((batch, menus), end=2, stress=stress)
    day = DAYS[1]
    equity = book.equity[-1]
    menu = menus[day]
    menu.close.trends = dict.fromkeys(book.holdings, (None, D(0)))
    # Compare to a queue with no preliminary affordability test. The original offer
    # still checks fees, industry, exact lots and remaining equity for every candidate.
    for prices in (
        (10, 8, 5),
        (45, 10, 5),
        (100, 80, 10),
        (60, 80, 100),
        (41, 40, 5),
        (55, 5, 8),
    ):
        names = SYMBOLS[8:11]
        for s, price in zip(names, prices, strict=True):
            batch.inputs.quotes[s, day].close = D(price)
            menu.close.watch[s].annual_cash = (D(1),) * 3
        batch.inputs.industries[day][names[-1]] = batch.inputs.industries[day][SECOND]
        _queue(batch, menus, day, names)
        unrestricted = [(rank, p, D()) for rank, p in enumerate(menu.close["income"], 1)]
        offers = []
        for old in sorted(book.holdings):
            offer = rule._comparison(book, batch.day(day), menu, equity, old, unrestricted, set())
            if isinstance(offer, dict):
                offers.append(dict(offer, momentum_60=D(0)))
        expected = max(offers, key=lambda o: o["advantage_3x"], default=None)
        actual = rule._choice(book, batch.day(day), menu, equity, set(), control=False)
        assert actual == expected
