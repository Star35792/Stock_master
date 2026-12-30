"""Buy-only attribution on synthetic original ledgers, including suspended distributions."""

import json
from decimal import Decimal as D, localcontext
from types import SimpleNamespace as Row

import pytest

from app.backtest.stock_scenario import ExDateEvent
from scripts.research import (
    income_contributions as pnl,
    lake_replay_audit as audit,
    mixed_cash_orders as orders,
)
from tests import test_mixed_stock_actions as actions
from tests.test_mixed_cash_account import DAYS, PICKS, S, environment
from tests.test_stock_settlement_delays import setup_case


class _Refill(audit.AuditedBook):
    def decision(self, market, candidates, equity):
        plan = super().decision(market, candidates, equity)
        if market.day == DAYS[1]:
            return {S: orders.Target(600, orders.SEAT)}
        return plan


def _launch(*, supplemental=True, stress=False, empty=False):
    batch = environment()
    batch.inputs.events = {
        DAYS[4]: {S: ExDateEvent(D(".10005"), D(".101"), "mixed", None, True)},
        DAYS[5]: {S: ExDateEvent(D(), D(), "unsupported", (D(".1"), D(2)))},
        DAYS[6]: {S: ExDateEvent(D(), D(".1"), "bonus_share", None, True)},
        DAYS[7]: {S: ExDateEvent(D(".15"), D(), "cash_dividend")},
    }
    cls = audit.AuditedBook if empty else _Refill
    setup = audit.study.ledger.Setup("exit_daily", 60, 0, supplemental, stress)
    book = cls(setup, batch.funds)
    for day in DAYS:
        menu = Row(day=day, close={"income": () if empty else PICKS[:1]})
        book.step(batch.day(day), {setup.name: menu})
    return book, book.outcome(DAYS)


@pytest.mark.parametrize("stress", [False, True])
def test_two_lots_one_rounding_no_double_count_or_pending_tax_debit(stress):
    book, row = _launch(stress=stress)
    assert row["declined"] == 1 and row["pending_tax"] > 0 and row["tax"] == 0
    with localcontext(prec=3):
        result = pnl.by_symbol(book, row)
    # 600 * .10005 rounds to 60.03, while rounding each purchase lot gives 60.04.
    assert result[S] == dict(
        first=1,
        day=DAYS[1],
        fills=2,
        bought=600,
        shares=726,
        amount=D(6000),
        price_pnl=D(1260),
        dividend=D("168.93"),
        friction=row["friction"],
        net=row["final"] - D(50000),
    )
    assert row == book.outcome(DAYS)


def test_empty_is_not_an_interrupted_account():
    assert pnl.by_symbol(*_launch(empty=True)) == {}
    book, row = _launch(supplemental=False)
    assert "blocked" in row
    with pytest.raises(ValueError, match="complete"):
        pnl.by_symbol(book, row)


def test_suspension_cash_and_share_credit_each_count_once_on_release():
    case = setup_case()
    p, mixed = case.inputs, actions.mixed
    inputs = mixed.replay.ReplayInputs(
        p.quotes,
        p.calendar,
        p.marks,
        case.events,
        case.industries,
        p.audit,
        frozenset(p.suspended_days),
    )
    stocks, held = mixed.Ledger(supplemental=True), {}
    symbol = next(iter(case.events[case.days[2]]))
    for i, day in enumerate(case.days):
        actions.settle(stocks, held, day, inputs, case.facts, buys={symbol: 1000} if i == 1 else {})
        if i == 2:
            with pytest.raises(ValueError, match="unmatched"):
                pnl._distributions(stocks)
    assert pnl._distributions(stocks) == ({symbol: D("60.02")}, {symbol: 200})
    next(e for e in stocks._actions if e["kind"] == "released")["added"] += 1
    with pytest.raises(ValueError, match="deferred"):
        pnl._distributions(stocks)


@pytest.mark.parametrize("damage", ["sale", "cash", "gross", "grants", "rate", "rights", "pnl"])
def test_unexplained_entitlements_and_non_buy_fills_fail_closed(damage):
    book, row = _launch()
    if damage in ("sale", "cash"):
        fill = list(book.fills[0])
        fill[3 if damage == "sale" else 7] *= -1
        book.fills[0] = tuple(fill)
    elif damage == "gross":
        row["stock_gross"] += D(".01")
    elif damage == "grants":
        book.holdings[S] += 1
    elif damage == "rate":
        book.stocks._actions[0]["cash_per_share"] += D(".000001")
    elif damage == "rights":
        next(e for e in book.stocks._actions if e["kind"] == "declined_rights")["cash_effect"] = D(
            1
        )
    else:
        row["stock_pnl"] += 1
    with pytest.raises(ValueError):
        pnl.by_symbol(book, row)


def test_split_keeps_the_sign_of_a_losing_omitted_holding_across_archive_roundtrip():
    def stock(price, cash, fee):
        return dict(
            price_pnl=D(price), dividend=D(cash), friction=D(fee), net=D(price + cash - fee)
        )

    left = {"C": stock(9, 1, 1), "A": stock(5, 2, 1)}
    right = {"C": stock(3, 0, 2), "B": stock(-8, 2, 1)}
    result = pnl.split(json.loads(json.dumps(left, default=str)), right)
    assert result == dict(
        common=("C",),
        left_only=("A",),
        right_only=("B",),
        common_delta=D(8),
        left_net=D(6),
        right_net=D(-7),
        price_delta=D(19),
        dividend_delta=D(1),
        friction_delta=D(-1),
        delta=D(21),
    )
    assert pnl.split(right, left)["delta"] == -result["delta"]
    assert pnl.split({}, {})["delta"] == 0
    right["B"]["net"] = D()
    with pytest.raises(ValueError, match="difference"):
        pnl.split(left, right)
