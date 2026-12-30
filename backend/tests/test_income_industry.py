"""Exercise both industry passes on the shared close and next-open ledger."""

from dataclasses import replace
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from scripts.research import income_industry as rules
from tests.test_income_holdings import DAYS, SYMBOLS, _book, _step, orders

ARMS = (rules.UNIQUE, rules.PRIORITY)


def _start(name, **kwargs):
    book, batch = _book(name=name, **kwargs)
    book.active = rules.policy(name)
    return book, batch


def _reserve(book, market, symbols=SYMBOLS):
    queue = tuple(orders.rank.Pick(s, market.industry(s), D(1), "income") for s in symbols)
    menu = Row(day=market.day, close={"income": queue})
    equity = book.equity[-1] if book.equity else D(50000)
    plan = book.active.decide(book, market, menu, equity)
    assert menu.close["income"] is queue
    book._schedule(market, plan, equity, set(), {}, book.cash)
    assert sum(o.reserve for o in book.pending) <= book.cash
    return [(o.symbol, o.quantity) for o in book.pending]


@pytest.mark.parametrize("stress", [False, True])
def test_four_sectors_eight_names_and_unmodified_h_share_one_panel(stress):
    i, batch = _start(rules.UNIQUE, offset=2, stress=stress)
    j, _ = _start(rules.PRIORITY, offset=2, stress=stress)
    h, _ = _book(name="exit_daily", offset=2, stress=stress)
    for index, _ in enumerate(DAYS):
        for book in (i, j, h):
            _step(book, batch, SYMBOLS)
            if index < 2:
                assert not book.pending and not book.audit["industry_closes"]
    for book, sequence, repeated in (
        (i, SYMBOLS[::2], 0),
        (j, SYMBOLS[::2] + SYMBOLS[1::2], 4),
        (h, SYMBOLS, 0),
    ):
        row = book.outcome(DAYS)
        assert [f[2] for f in book.fills] == list(sequence)
        assert book.holdings == dict.fromkeys(sequence, 500)
        assert row["trades"] == len(sequence) and not row["journal"]["exits"]
        assert book.active.budget == orders.DEFAULT_BUDGET
        assert row["audit"]["industry_repeat_targets"] == repeated
    assert i.audit["industry_first_targets"] == j.audit["industry_first_targets"] == 4
    assert i.audit["industry_empty_seats"] == 4 * (len(DAYS) - 2)
    assert j.audit["industry_closes"] == 1 and j.audit["industry_empty_seats"] == 0
    assert not any(k.startswith("industry_") for k in h.audit)


@pytest.mark.parametrize("name", ARMS)
def test_unavailable_expensive_and_fee_short_heads_never_occupy_an_industry(name):
    book, batch = _start(name)
    book.days = [DAYS[0]]
    market = batch.day(DAYS[0])
    for k, up in ((0, None), (2, D(100)), (4, D("62.50"))):
        market._limits[SYMBOLS[k]] = up, D(9)
    expected = [1, 3, 5, 6] + ([7] if name == rules.PRIORITY else [])
    assert _reserve(book, market) == [(SYMBOLS[k], 500) for k in expected]


@pytest.mark.parametrize("name", ARMS)
@pytest.mark.parametrize("stress", [False, True])
def test_first_pass_accounts_for_previous_reservations_before_accepting_a_lot(name, stress):
    book, batch = _start(name, stress=stress)
    book.days, book.cash = [DAYS[0]], D(6700)
    market = batch.day(DAYS[0])
    market._limits[SYMBOLS[2]] = D(12), D(9)
    # After 500 shares at 11 plus fees, a lot at 12 no longer fits. Its peer at 11 does.
    assert _reserve(book, market) == [(SYMBOLS[0], 500), (SYMBOLS[3], 100)]
    assert book.audit["industry_repeat_targets"] == 0


@pytest.mark.parametrize("name", ARMS)
def test_next_open_rejection_releases_the_sector_for_the_next_close(name):
    book, batch = _start(name)
    a, b = SYMBOLS[:2]
    batch.inputs.quotes[a, DAYS[1]].open = D(11)
    _step(book, batch, (a,))
    assert book.pending[0].symbol == a and not book.holdings
    _step(book, batch, (b,))
    assert not book.holdings and book.log[-1][-1] == "limit_up"
    assert book.pending[0].symbol == b
    _step(book, batch)
    assert book.holdings == {b: 500} and len(book.fills) == 1
    assert book.audit["industry_first_targets"] == 2


@pytest.mark.parametrize("name", ARMS)
def test_sector_merger_keeps_all_positions_and_caps_repeated_reservations(name):
    book, batch = _start(name)
    owned = SYMBOLS[:6:2]
    _step(book, batch, owned)
    # Three existing holdings now belong to sector_3. Sector_0 becomes available.
    for s in owned:
        batch.inputs.industries[DAYS[1]][s] = "sector_3"
    _step(book, batch, (SYMBOLS[6], SYMBOLS[1], SYMBOLS[7]))
    assert book.holdings == dict.fromkeys(owned, 500)
    expected = [(SYMBOLS[1], 500)]
    if name == rules.PRIORITY:
        expected.append((SYMBOLS[6], 400))
        assert book.pending[-1].reserve + D(15000) <= D(".4") * book.equity[-1]
    assert [(o.symbol, o.quantity) for o in book.pending] == expected


@pytest.mark.parametrize("damage", ["missing", "blank", "mismatch", "duplicate", "held"])
def test_unknown_or_inconsistent_labels_cannot_create_an_industry(damage):
    book, batch = _start(rules.UNIQUE)
    a, b = SYMBOLS[:2]
    _step(book, batch, (a,))
    _step(book, batch)
    market = batch.day(DAYS[1])
    pick = orders.rank.Pick(b, market.industry(b), D(1), "income")
    if damage == "held":
        market.industries.pop(a)
    elif damage in ("blank", "missing"):
        market.industries[b] = " " if damage == "blank" else "unknown"
        pick = replace(pick, industry=market.industry(b))
    elif damage == "mismatch":
        pick = replace(pick, industry="changed")
    queue = (pick, pick) if damage == "duplicate" else (pick,)
    menu = Row(day=market.day, close={"income": queue})
    with pytest.raises(ValueError, match="industry"):
        book.active.decide(book, market, menu, book.equity[-1])


def test_unknown_policy_does_not_fall_back_to_an_industry_rule():
    with pytest.raises(ValueError, match="policy"):
        rules.policy("exit_daily")
