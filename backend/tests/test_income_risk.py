"""Synthetic income risk decisions, plus the full reservation, sale and tax path."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D, localcontext
from fractions import Fraction as F
from types import SimpleNamespace as Row

import pytest

from app.strategies.income_risk import Decision, Entry, Mark, review
from scripts.research import income_risk as risk, lake_replay_audit as audit
from tests.test_income_holdings import DAYS, SYMBOLS, S, _book

ENTRY = Entry(S, DAYS[0], DAYS[1], D(".125"), D(".01"), F(1, 20))
FIRST = Mark(S, 1, DAYS[1], 500, D(10), D(50000), D(".02"), F(1, 20))
NOW = replace(FIRST, session=21, day=DAYS[21])


@pytest.mark.parametrize(
    "changes",
    [
        dict(volatility=D(".0125")),  # equal seat risk
        dict(yield_score=F(1, 10)),  # equal income per unit of risk
        dict(equity=D(100000)),  # down to 5% of NAV
        dict(volatility=D(".005"), yield_score=F(1, 1000)),
        dict(yield_score=F(1, 5)),
    ],
)
def test_both_inequalities_must_be_strict_at_both_closes(changes):
    assert review(ENTRY, NOW) == Decision.WATCH
    assert review(ENTRY, replace(NOW, **changes), FIRST) == Decision.HOLD
    assert review(ENTRY, NOW, replace(FIRST, **changes)) == Decision.WATCH
    assert review(ENTRY, NOW, FIRST) == Decision.EXIT


def test_precision_is_not_a_silent_tie_breaker():
    mark = replace(NOW, volatility=D(".0125000000000000000000000000000001"))
    with localcontext(prec=4):
        assert review(ENTRY, mark, FIRST) == Decision.EXIT
        assert (
            review(ENTRY, replace(NOW, yield_score=F(1, 10) - F(1, 10**50)), FIRST) == Decision.EXIT
        )


@pytest.mark.parametrize("field", ["volatility", "yield_score"])
def test_unknown_evidence_is_not_loss_of_the_investment_case(field):
    missing = {field: None}
    assert review(replace(ENTRY, **missing), NOW, FIRST) == Decision.MISSING
    assert review(ENTRY, replace(NOW, **missing), FIRST) == Decision.MISSING
    assert review(ENTRY, NOW, replace(FIRST, **missing)) == Decision.WATCH


@pytest.mark.parametrize(
    "changes",
    [
        dict(session=0),
        dict(session=2),
        dict(day=DAYS[0]),
        dict(day=DAYS[21]),
        dict(symbol=SYMBOLS[1]),
    ],
)
def test_wrong_observation_cannot_be_reused(changes):
    with pytest.raises(ValueError, match="prior"):
        review(ENTRY, NOW, replace(FIRST, **changes))
    with pytest.raises(ValueError, match="prior"):
        review(replace(ENTRY, opened=DAYS[3]), NOW, FIRST)


@pytest.mark.parametrize(
    "changes",
    [dict(volatility=0.01), dict(yield_score=0.05), dict(volatility=D(0)), dict(close=D("NaN"))],
)
def test_malformed_numeric_data_is_not_missing(changes):
    with pytest.raises(ValueError):
        replace(NOW, **changes)


class _Close(dict):
    def __init__(self, market, picks, watch):
        super().__init__(
            income=tuple(
                risk.orders.rank.Pick(s, market.industry(s), D(1), "income") for s in picks
            )
        )
        self.watch = watch


def _launch(*, stress=False, supplemental=False, offset=0, count=24):
    _, batch = _book(name=risk.NAME)
    days = [DAYS[0] + timedelta(days=i) for i in range(count)]
    batch.funds.days = days
    for day in days[len(DAYS) :]:
        batch.inputs.industries[day] = batch.inputs.industries[DAYS[0]].copy()
        batch.inputs.quotes[S, day] = Row(
            **dict(vars(batch.inputs.quotes[S, DAYS[0]]), trade_date=day)
        )
        batch.policy.status[S, day] = "normal"
        batch.policy.bands[S, day] = ("test", D(11), D(9))
    cfg = audit.study.ledger.Setup(risk.NAME, 60, offset, supplemental, stress)
    book = audit.AuditedBook(cfg, batch.funds, trace=True)
    book.active = risk.policy()
    return book, batch, days


def _step(book, batch, day, *, picks=(S,), sigma=".02", income=F(1, 20), defer=False):
    market = batch.day(day)
    if defer:
        market._limits[S] = None, None
    watch = {} if sigma is None else {S: Row(volatility=D(sigma), yield_score=income)}
    menu = Row(day=day, close=_Close(market, picks, watch))
    book.step(market, {risk.NAME: menu})
    assert book.failure is None


@pytest.mark.parametrize("stress", [False, True])
@pytest.mark.parametrize("supplemental", [False, True])
def test_anchor_is_frozen_before_purchase_and_the_fill_day_counts(stress, supplemental):
    book, batch, days = _launch(stress=stress, supplemental=supplemental)
    for i, day in enumerate(days):
        # No continuous breach requirement. The middle observations are healthy.
        _step(book, batch, day, sigma=".02" if i in (1, 21) else ".01")
    row = book.outcome(days)
    journal = row["journal"]
    (event,) = journal["exits"]
    anchor, reentry = journal["anchors"]
    assert event["reason"] == "risk_budget" and event["signal"] == days[21]
    assert event["filled"] == (days[22], D(10))
    assert event["evidence"]["anchor"] == anchor
    assert anchor["signal"] == days[0] and anchor["opened"] == days[1]
    assert anchor["volatility"] == D(".01") and anchor["yield_score"] == F(1, 20)
    assert event["evidence"]["previous"]["day"] == days[1]
    assert event["evidence"]["current"]["day"] == days[21]
    assert reentry["signal"] == days[22] and reentry["opened"] == days[23]
    assert [r[3] for r in row["trace"]["fills"]] == [500, -500, 500]
    assert row["audit"]["risk_reentries"] == 1
    assert row["stock_gross"] == D(50) and row["tax"] == D(10)
    assert row["final"] == D(50040) - row["friction"]
    encoded = audit.base.encoded(row)
    assert encoded["journal"]["anchors"][0]["yield_score"] == "1/20"
    assert audit.base.report._values(encoded, len(days) - 1)["exit_fills"] == 1


def test_missing_closes_consume_slots_and_a_rejected_purchase_never_creates_an_anchor():
    book, batch, days = _launch()
    batch.inputs.quotes[S, days[1]].open = D(11)
    for i, day in enumerate(days):
        _step(book, batch, day, sigma=None if i == 2 else ".01" if i == 1 else ".02")
    row = book.outcome(days)
    assert row["audit"]["reject_limit_up"] == row["audit"]["risk_missing_observations"] == 1
    (anchor,) = row["journal"]["anchors"]
    assert anchor["signal"] == days[1] and anchor["opened"] == days[2]
    assert anchor["volatility"] == D(".01")
    (event,) = row["journal"]["exits"]
    assert event["signal"] == days[23] and event["filled"] is None
    assert row["pending"] == row["audit"]["exit_pending"] == row["audit"]["exit_unresolved"] == 1


def test_incomplete_entry_uses_no_future_backfill_or_rank_exit():
    book, batch, days = _launch()
    for i, day in enumerate(days):
        _step(book, batch, day, picks=(S,) if i == 0 else (), income=None if i == 0 else F(1, 40))
    row = book.outcome(days)
    assert row["trades"] == 1 and not row["journal"]["exits"]
    assert row["audit"]["risk_missing_anchors"] == 1
    assert row["audit"]["risk_missing_observations"] == len(days) - 1


@pytest.mark.parametrize("defer", [False, True])
def test_unavailable_or_rejected_sale_keeps_original_intent_until_filled(defer):
    book, batch, days = _launch()
    if not defer:
        batch.inputs.quotes[S, days[22]].open = D(9)
    for i, day in enumerate(days):
        _step(book, batch, day, sigma=".02" if i in (1, 21) else ".01", defer=defer and i == 21)
    row = book.outcome(days)
    (event,) = row["journal"]["exits"]
    assert event["signal"] == days[21] and event["filled"][0] == days[23]
    assert event["deferred"] == ([days[21]] if defer else [])
    if not defer:
        assert event["orders"][0][-1] == "limit_down"
    assert row["audit"]["exit_orders"] == (1 if defer else 2)
    assert row["audit"]["exit_fills"] == 1 and row["audit"]["exit_pending"] == 0
    assert row["pending"] == 1  # New buy signal, no use of the future opening.


def test_reentry_cannot_confirm_against_pre_sale_history():
    book, batch, days = _launch(count=45)
    for i, day in enumerate(days):
        _step(book, batch, day, sigma=".01" if i == 0 else ".02" if i <= 22 else ".04")
    row = book.outcome(days)
    assert [e["signal"] for e in row["journal"]["exits"]] == [days[21], days[43]]
    last = row["journal"]["exits"][-1]["evidence"]
    assert last["previous"]["day"] == last["anchor"]["opened"] == days[23]
    assert last["anchor"]["volatility"] == D(".02")


def test_full_book_does_not_anticipate_a_vacancy_and_two_exits_resolve_separately():
    book, batch, days = _launch()
    batch.inputs.quotes[S, days[22]].open = D(9)
    first_two = SYMBOLS[:2]
    for i, day in enumerate(days):
        market = batch.day(day)
        watch = {
            s: Row(volatility=D(".01" if not i else ".02"), yield_score=F(1, 20)) for s in first_two
        }
        picks = SYMBOLS if i == 0 else ("600099.SH",)
        menu = Row(day=day, close=_Close(market, picks if i <= 21 else (), watch))
        book.step(market, {risk.NAME: menu})
        if i == 21:
            assert len(book.holdings) == 8
            assert [(o.symbol, o.quantity) for o in book.pending] == [(s, -500) for s in first_two]
        if i == 22:
            assert len(book.holdings) == 7 and list(book.active.live) == [S]
    row = book.outcome(days)
    assert row["audit"]["exit_signals"] == row["audit"]["exit_fills"] == 2
    assert row["audit"]["exit_orders"] == 3 and row["audit"]["exit_rejects"] == 1
    assert row["audit"]["risk_missing_anchors"] == 6 and len(book.holdings) == 6


def test_clocks_do_not_change_the_economic_path_or_entry_anchor():
    paths = []
    for interval in (20, 60):
        book, batch, days = _launch(count=42)
        book.setup = replace(book.setup, interval=interval)
        for i, day in enumerate(days):
            _step(book, batch, day, sigma=".02" if i in (20, 40) else ".01")
        row = book.outcome(days)
        assert row["audit"]["off_cycle_exits"] == int(interval == 60)
        paths.append((row["path_sha256"], row["journal"], row["final"]))
    assert paths[0] == paths[1]


def test_pending_purchase_tampering_and_late_start():
    book, batch, days = _launch(offset=3)
    for day in days[:4]:
        _step(book, batch, day)
    assert not book.holdings and not book.active.anchors
    assert book.pending[0].signal == days[3]
    book.pending = (replace(book.pending[0], signal=days[1]),)
    with pytest.raises(ValueError, match="changed after reservation"):
        book.active.finish(book)
