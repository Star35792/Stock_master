"""Attribute a five-name drawdown against an eight-name book with a later low."""

from datetime import date
from decimal import Decimal as D, localcontext
from types import SimpleNamespace as Row

import pytest

from scripts.research import income_drawdown as audit

DAYS = [date(2024, 1, day) for day in range(2, 6)]
SYMBOLS = tuple(f"60000{i}.SH" for i in range(8))


def _book(n):
    levels = (
        ["49995.0000", "50995.0000", "50195.5100", "50395.5100"]
        if n == 5
        else ["49992.0000", "50392.0000", "50092.5100", "49492.5100"]
    )
    stocks = {
        s: dict(
            day=str(DAYS[0]),
            shares=100,
            bought=100,
            fills=1,
            amount="1000",
            friction="1",
            dividend="0.51" if i == 1 else "0",
            net={0: "399", 1: "-0.49", 5: "-901"}.get(i, "-1"),
        )
        for i, s in enumerate(SYMBOLS[:n])
    }
    with localcontext(prec=28):
        depth = D(levels[2 if n == 5 else 3]) / D(levels[1]) - 1
    return dict(
        name=audit.study.breadth.FULL if n == 5 else audit.study.HOLD,
        first_signal="2023-12-29",
        offset=0,
        stress=False,
        interval=60,
        supplemental=False,
        drawdown=str(depth),
        peak_date=str(DAYS[1]),
        trough_date=str(DAYS[2 if n == 5 else 3]),
        observations=len(DAYS),
        observation={"stocks": stocks},
        grants=0,
        tax="0",
        journal={"exits": []},
        equity_sha256=audit.replay.digest(levels),
    )


def _market():
    prices = {0: [10, 20, 12, 14], 5: [10, 4, 9, 1]}
    quotes = {
        (s, d): Row(
            symbol=s,
            trade_date=d,
            close=D(prices.get(i, [10] * 4)[k]).quantize(D("0.0001")),
            is_suspended=False,
            is_suspect=False,
            quality_status="trusted",
            adjust_type="none",
            security_type="stock",
        )
        for i, s in enumerate(SYMBOLS)
        for k, d in enumerate(DAYS)
    }
    event = Row(kind="cash_dividend", extra_shares=D(), cash_per_share=D("0.00505"))
    inputs = Row(
        events={DAYS[2]: {SYMBOLS[1]: event}},
        quotes=quotes,
        industries=dict.fromkeys(DAYS, {}),
        marks={},
        suspended_days=frozenset(),
    )
    return audit.venue.Batch(
        catalog=Row(admits=lambda *_: True, can_add=lambda *_: True),
        inputs=inputs,
        policy=Row(status={}),
        facts=None,
        funds=None,
        limits={},
        days=DAYS,
        proof={},
        confirmed_halts=frozenset(),
    )


def test_window_change_and_extra_holdings_reconcile_separately():
    market, left, right = _market(), _book(5), _book(8)
    halt = SYMBOLS[3], DAYS[1]
    del market.inputs.quotes[halt]
    market.inputs.suspended_days = market.confirmed_halts = frozenset({halt})
    result = audit.attribute(left, right, DAYS, market)
    assert result["five_dates"] == ["2024-01-03", "2024-01-04"]
    assert result["eight_dates"] == ["2024-01-03", "2024-01-05"]
    assert abs(result["omitted"] + D(500) / D(50392)) < D("1e-25")
    assert abs(result["timing"] - D(600) / D(50392)) < D("1e-25")
    assert abs(result["five"][SYMBOLS[1]] - D(".51") / D(50995)) < D("1e-25")
    assert result["delta"] > 0
    assert abs(sum(result[k] for k in ("common", "omitted", "timing")) - result["delta"]) < D(
        "1e-25"
    )


@pytest.mark.parametrize(
    ("key", "value"),
    [("first_signal", "2023-12-28"), ("stress", True), ("interval", 20), ("supplemental", True)],
)
def test_incompatible_starts_and_costs_never_pair(key, value):
    with pytest.raises(ValueError, match="matching"):
        audit.attribute(_book(5), _book(8) | {key: value}, DAYS, _market())


@pytest.mark.parametrize(
    "damage", ("middle", "first", "event", "refill", "grant", "depth", "date", "cash")
)
def test_mismatched_evidence_is_rejected_even_if_terminal_equity_matches(damage):
    market, row = _market(), _book(5)
    if damage == "middle":
        market.inputs.quotes[SYMBOLS[0], DAYS[1]].close += D(".01")
    elif damage == "first":
        del market.inputs.quotes[SYMBOLS[0], DAYS[0]]
    elif damage == "event":
        market.inputs.events[DAYS[2]][SYMBOLS[1]].kind = "unsupported"
    elif damage == "refill":
        row["observation"]["stocks"][SYMBOLS[1]]["fills"] += 1
    elif damage == "grant":
        row["grants"] = 1
    elif damage == "depth":
        row["drawdown"] = "0"
    elif damage == "date":
        row["peak_date"] = str(DAYS[0])
    else:
        row["observation"]["stocks"][SYMBOLS[1]]["dividend"] = ".50"
    with pytest.raises(ValueError):
        audit.attribute(row, _book(8), DAYS, market)


@pytest.mark.parametrize("damage", ["missing", "unverified", "suspect", "delisted", "synthetic"])
def test_reject_bad_marks_even_if_the_price_and_daily_nav_would_not_change(damage):
    market = _market()
    key = SYMBOLS[3], DAYS[1]
    if damage in ("missing", "unverified"):
        del market.inputs.quotes[key]
        if damage == "unverified":
            market.inputs.suspended_days = frozenset({key})
    elif damage == "suspect":
        market.inputs.quotes[key].is_suspect = True
    elif damage == "delisted":
        market.catalog.admits = lambda *args: args != key
    else:
        market.inputs.marks[key] = market.inputs.quotes[key]
    with pytest.raises(audit.venue.UnsettledStockAction):
        audit.attribute(_book(5), _book(8), DAYS, market)
