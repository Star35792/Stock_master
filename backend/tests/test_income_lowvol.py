"""Exact window and cross-section checks using synthetic prices and an in-memory lake."""

import json
from datetime import timedelta
from decimal import Decimal as D, localcontext
from fractions import Fraction as F
from statistics import pvariance
from types import SimpleNamespace

import pytest

from app.strategies import income_lowvol as model
from app.strategies.income_impact import Quote
from scripts.research import income_lowvol as rule
from tests.test_income_demand import DAYS, SYMBOLS, snapshot as snapshot
from tests.test_main_board_price_queues import _stock


def test_rolling_both_variances_equal_independent_direct_calculations():
    prices = [Quote(1000 + (i * 67) % 149, 10000) for i in range(277)]
    prices[0] = Quote(1000, None, D("1.50"))
    prices[48] = Quote(1085, 10000, D(".01234567"))
    prices[238] = Quote(1031, 10000, D(".000001"))
    returns = [
        (b.close_fen + 100 * F(b.cash_per_share)) / a.close_fen - 1
        for a, b in zip(prices[:-1], prices[1:], strict=True)
    ]
    targets = {240, 241, 245, 258, 263, 276}
    with localcontext(prec=2):
        actual = model.risks(prices, targets)
    assert actual.keys() == targets
    for i in targets:
        assert actual[i] == (pvariance(returns[i - 240 : i]), pvariance(returns[i - 20 : i]))
    assert model.risks(prices[:241], {240})[240] == actual[240]


def test_price_only_anchor_ex_date_and_first_recovery_after_each_gap():
    prices = [Quote(1000, 1000)] * 10 + [Quote(995, 1000, D(".05"))] + [Quote(995, 1000)] * 249
    assert model.risks(prices, {240})[240] == (0, 0)
    prices[12] = Quote(995, None)
    assert model.risks(prices, {251, 252}) == {251: None, 252: (0, 0)}
    prices[12] = None
    assert model.risks(prices, {252, 253}) == {252: None, 253: (0, 0)}
    with pytest.raises(ValueError, match="241"):
        model.risks(prices, {239})


def test_yield_first_then_variance_ties_by_symbol_then_restore_yield_and_gate_trend(monkeypatch):
    rows = [
        _stock(i, payout=F(i, 1000) if i <= 76 else None, now="0" if i == 51 else ".1")
        for i in range(1, 78)
    ]
    screen = rule.screen(rows)
    assert screen.original == tuple(p.symbol for p in rule.stocks.day(rows)[0]["income"])
    assert (screen.eligible, screen.dividends) == (77, 76)
    assert [int(p.symbol[:6]) for p in screen.picks] == list(range(76, 1, -1))
    reviews = {}
    for pick in screen.picks:
        i = int(pick.symbol[:6])
        reviews[pick.symbol] = (
            (None, "missing_bar", "x")
            if i == 76
            else (model.Risk(F(), F((i - 41) ** 2)), None, "x")
        )
    result = rule.decide(DAYS[-1], DAYS[0], screen, reviews)
    assert result.complete == 74
    # The lowest 50 codes among 2..75 are 2..51. Stock 51 fails *after* the cut.
    # The short screen keeps 16..65, breaking the tie between stocks 16 and 66.
    for name, first in zip(rule.ARMS, (51, 75, 65), strict=True):
        assert [int(p.symbol[:6]) for p in result.queues[name]] == [
            i for i in range(first, first - 16, -1) if i != 51
        ]
    with pytest.raises(ValueError, match="observations"):
        rule.decide(DAYS[-1], DAYS[0], screen, {**reviews, rows[0].symbol: (None, None, "")})
    monkeypatch.setattr(rule.stocks.panel.venue, "SAMPLE", 1)
    proof = rule._summary({DAYS[-1]: result})
    rule.validate_proof(proof)
    assert proof["narrowed_days"] == 1
    assert all(v["members"] == v["lists"] == 1 for v in proof["differences"].values())
    assert proof["counts"][rule.NAME] == dict(kept=50, head=16, selected=15, empty_days=0)


@pytest.mark.parametrize("value", [F(-1, 1000), 0.1])
def test_negative_variance_and_floating_point_inputs_are_rejected_even_in_thin_pools(value):
    with pytest.raises(ValueError, match="coverage"):
        model.select(("A",), {"A": model.Risk(F(), value)}, {"A"})


def test_high_yield_ties_and_disjoint_requests_do_not_expand_to_entire_stock_history():
    assert model.high_yield({str(i): 1 for i in reversed(range(100, 181))}) == tuple(
        str(i) for i in range(100, 175)
    )
    visible, empty = rule.screen([_stock(1, payout=F(1, 3))]), rule.screen([])
    screens = {i: visible if i in (0, 240, 481, 723) else empty for i in range(724)}
    assert list(rule._spans(screens)) == [("000001.SZ", [240, 480, 721]), ("000001.SZ", [963])]


@pytest.fixture
def history(snapshot, monkeypatch):
    # Extend the existing 61-session synthetic view to cover 240 warmup + 4 signal days.
    snapshot.append("""
        INSERT INTO control.market.trading_calendar
            SELECT c.* REPLACE (trade_date+61*i::INT AS trade_date)
            FROM control.market.trading_calendar c CROSS JOIN range(1,4) t(i);
        INSERT INTO market.daily_bar
            SELECT b.* REPLACE (trade_date+61*i::INT AS trade_date,
                                selected_raw_id+1000*i AS selected_raw_id)
            FROM market.daily_bar b CROSS JOIN range(1,4) t(i);
        INSERT INTO control.market.security_status_event
            SELECT e.* REPLACE (trade_date+61*i::INT AS trade_date)
            FROM control.market.security_status_event e CROSS JOIN range(1,4) t(i);
        UPDATE market.daily_bar SET amount=NULL
            WHERE symbol='600001.SH' AND trade_date='2025-01-01';
        UPDATE control.market.security_status_event SET status='st'
            WHERE symbol='600002.SH' AND trade_date='2025-02-02';
        CREATE TABLE market.corporate_action AS
            SELECT '600003.SH' symbol,DATE '2025-01-01' ex_date,1 id,'mixed' action_type,
                   .10 cash_dividend,'fixture' source_name,.1 bonus_share_ratio,
                   NULL transfer_share_ratio,NULL rights_issue_ratio,NULL rights_issue_price,
                   NULL split_ratio,NULL record_date,NULL payment_date;
    """)
    rows = [_stock(i, payout=F(i, 100))._replace(symbol=s) for i, s in enumerate(SYMBOLS[:4], 1)]

    def stream(h, observe, *, progress):
        for day in h.days[-4:]:
            observe(day, rows)
        return {"synthetic": 1}

    monkeypatch.setattr(rule.stocks.panel, "stream", stream)
    monkeypatch.setattr(rule.stocks.panel.venue, "SAMPLE", 4)
    monkeypatch.setattr(rule.reference, "SOURCE", rule.digest({"synthetic": 1}))
    return SimpleNamespace(days=[DAYS[0] + timedelta(days=i) for i in range(244)])


def test_first_signal_has_full_prehistory_and_later_bars_cannot_change_it(history, snapshot):
    daily, proof = rule.prepare(history)
    first = daily[history.days[240]]
    assert first.start == history.days[0] and first.complete == 1
    assert proof["candidates"] == 16 and proof["complete"] == 7
    assert proof["excluded"] == dict(unsupported_action=1, blocked_status=4, missing_bar=4)
    for name in rule.ARMS:
        assert [p.symbol for p in first.queues[name]] == [SYMBOLS[0]]
        assert proof["counts"][name] == dict(kept=7, head=7, selected=7, empty_days=0)
    snapshot.append(
        "UPDATE market.daily_bar SET is_suspended=true WHERE symbol='600001.SH' "
        "AND trade_date=(SELECT max(trade_date) FROM market.daily_bar)"
    )
    changed, revised = rule.prepare(history)
    assert all(changed[d] == daily[d] for d in history.days[240:-1])
    assert changed[history.days[-1]].complete == 1 and revised["complete"] == 6
    with pytest.raises(ValueError, match="changed"):
        rule.verify(changed, proof)


def test_read_only_queues_capacity_and_proof_tampering(history):
    daily, proof = rule.prepare(history)
    rule.verify(daily, json.loads(json.dumps(proof, sort_keys=True)))
    with pytest.raises(TypeError):
        daily[history.days[-1]].queues[rule.NAME] = ()
    with pytest.raises(TypeError):
        daily[history.days[-1]] = None
    with pytest.raises(ValueError):
        rule.validate_proof(dict(proof, snapshot=132))
    del proof["proof_sha256"]
    proof["counts"][rule.CONTROL]["kept"] = 8
    with pytest.raises(ValueError):
        rule.validate_proof(dict(proof, proof_sha256=rule.digest(proof)))
    with pytest.raises(ValueError, match="prehistory"):
        rule.prepare(SimpleNamespace(days=history.days[1:]))


def test_no_implicit_reader():
    with pytest.raises(ValueError, match="snapshot"):
        rule.prepare(None)
