"""Quote and bar inputs never imply acceptance, execution, fees or released shares."""

from dataclasses import FrozenInstanceError, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest

from app.market import cash_conditional as c
from app.market.cash_trading import CashInstrument

STOCK = CashInstrument("600000.SH", "stock", "listing")
FUND = CashInstrument("512480.SH", "domestic_equity_etf", "fund_terms")
DAY = date(2026, 6, 30)
NORMAL = dict(suspended=False, invalidated=False)


def at(hour, minute=0, second=0):
    return datetime(2026, 6, 30, hour, minute, second, tzinfo=c.SHANGHAI)


RULE = c.Condition(
    "sim-1", STOCK, DAY, 100, D("10.00"), D("9.90"),
    ((at(9, 30), at(11, 30)), (at(13), at(14, 57))),
)


def arm(rule=RULE, **overrides):
    args = dict(at=at(9, 20), held=200, sellable=100, **NORMAL)
    return c.arm(rule, **(args | overrides))


def quote(px="10", trade=None, received=None, asset=STOCK, *, trusted=True):
    trade = trade or at(10)
    return c.Quote(asset.symbol, D(px), trade, received or trade, trusted)


def request(state, **overrides):
    args = dict(at=at(10, 1), held=200, sellable=100, lower=D("9"), upper=D("11"), **NORMAL)
    return c.request(state, **(args | overrides))


@pytest.mark.parametrize("last", ["10", "9.99", "9.87", "9"])
def test_first_hit_consumes_the_watch_without_asserting_any_fill(last):
    start = arm()
    q = quote(last)
    hit = c.observe(start, q, **NORMAL)
    assert start.phase == "watching" and not start.latest
    assert hit.phase == "triggered" and hit.latest == q
    assert c.observe(hit, q, **NORMAL) == hit
    bounce = c.observe(hit, quote("10.45", at(10, 0, 1)), **NORMAL)
    assert bounce.phase == "triggered" and bounce.latest == q
    final, sell = request(bounce)
    assert final.phase == "requested" and final.terminal
    assert sell.key == RULE.key and sell.side == "sell" and sell.quantity == 100
    assert sell.limit == RULE.limit and sell.asset == STOCK
    assert sell.requested_at == at(10, 1) and sell.trade_date == DAY
    assert request(final) == (final, None)
    assert c.observe(final, quote("9.20", at(13, 3)), **NORMAL) is final
    with pytest.raises(FrozenInstanceError):
        sell.limit = D("9.20")


def test_no_hit_no_request_and_past_prices_cannot_replace_the_latest_trade():
    start = arm()
    high = c.observe(start, quote("10.01"), **NORMAL)
    waiting, sell = request(high)
    assert not sell and waiting.phase == "watching"
    old = c.observe(waiting, quote("9.5", at(9, 55), at(10, 2)), **NORMAL)
    assert old.phase == "watching" and old.latest == high.latest
    with pytest.raises(ValueError, match="ambiguous"):
        c.observe(high, quote("9.5", at(10), at(10, 2)), **NORMAL)
    hit = c.observe(start, quote("9.5"), **NORMAL)
    with pytest.raises(ValueError, match="ambiguous"):
        c.observe(hit, quote("10.01", at(10), at(10, 2)), **NORMAL)
    with pytest.raises(ValueError, match="out-of-order"):
        c.observe(waiting, quote("9.8", at(9, 50)), **NORMAL)


@pytest.mark.parametrize("event,phase", [
    (quote(trade=at(9, 20)), "watching"),
    (quote(trade=at(9, 25)), "watching"),
    (quote(trade=at(9, 29), received=at(9, 31)), "watching"),
    (quote(trade=at(9, 30)), "triggered"),
    (quote(trade=at(11, 30)), "watching"),
    (quote(trade=at(11, 29), received=at(13)), "watching"),
    (quote(trade=at(13)), "triggered"),
    (quote(trade=at(14, 57)), "expired"),
    (quote(trade=at(10)+timedelta(days=1)), "expired"),
    (quote(trade=at(10)-timedelta(days=1), received=at(10)), "watching"),
    (quote(trusted=False), "watching"),
])
def test_only_current_verified_trade_and_receipt_in_one_window(event, phase):
    assert c.observe(arm(), event, **NORMAL).phase == phase


def test_different_broker_windows_late_activation_and_utc_event_times():
    rule = replace(RULE, windows=((at(9, 25), at(14, 57)),))
    early = quote(trade=at(9, 25).astimezone(UTC))
    assert c.observe(arm(rule), early, **NORMAL).phase == "triggered"
    assert c.observe(arm(), early, **NORMAL).phase == "watching"
    late = arm(rule, at=at(10))
    for event in (quote(trade=at(9, 55), received=at(10)), quote(trade=at(10))):
        assert c.observe(late, event, **NORMAL).phase == "watching"
    hit = c.observe(late, quote(trade=at(10, 0, 1)), **NORMAL)
    final, intent = request(hit, at=at(14, 57))
    assert final.phase == "expired" and intent is None


def test_no_rearming_after_rejection_or_carrying_a_trigger_across_a_break():
    hit = c.observe(arm(), quote(trade=at(11, 29)), **NORMAL)
    final, intent = request(hit, at=at(13))
    assert intent is None and final.reason == "trigger_window_closed"
    assert c.observe(final, quote(trade=at(13, 5)), **NORMAL) is final
    assert request(final, at=at(13, 6)) == (final, None)


@pytest.mark.parametrize("flag", ["suspended", "invalidated"])
def test_a_halt_or_corporate_action_kills_watch_and_unsubmitted_trigger(flag):
    status = NORMAL | {flag: True}
    assert arm(**status).phase == "invalidated"
    active = arm()
    assert c.observe(active, quote(), **status).phase == "invalidated"
    off = c.advance(active, at=at(9, 45), **status)
    assert c.observe(off, quote(), **NORMAL) is off
    hit = c.observe(active, quote(), **NORMAL)
    final, intent = request(hit, **status)
    assert intent is None and final.phase == "invalidated"
    assert request(final) == (final, None)


@pytest.mark.parametrize("asset", [STOCK, FUND])
def test_sellable_and_odd_lot_rules_at_activation_and_request(asset):
    rule = replace(RULE, asset=asset, quantity=50)
    assert arm(rule, sellable=0).reason == "not_sellable"
    assert arm(rule, sellable=100).reason == "split_odd_lot"
    hit = c.observe(arm(rule, sellable=150), quote(asset=asset), **NORMAL)
    assert request(hit, sellable=0)[0].reason == "not_sellable"
    assert request(hit, sellable=100)[0].reason == "split_odd_lot"
    assert request(hit, sellable=150)[1].quantity == 50
    with pytest.raises(ValueError):
        arm(rule, held=100, sellable=101)


@pytest.mark.parametrize("lower,upper,reason", [
    (None, D(11), "unverified_band"), (D(10), D(10), "unverified_band"),
    (D("9.001"), D(11), "unverified_band"), (D(9), D("9.95"), "unverified_band"),
    (D("9.95"), D(11), "limit_outside_band"),
])
def test_unknown_band_or_inconsistent_limit_does_not_emit_an_order(lower, upper, reason):
    hit = c.observe(arm(), quote(), **NORMAL)
    rejected, intent = request(hit, lower=lower, upper=upper)
    assert rejected.reason == reason and rejected.terminal and intent is None
    assert request(rejected) == (rejected, None)


def test_etf_ticks_and_unverified_or_mismatched_messages():
    fund = replace(RULE, asset=FUND, trigger=D("9.999"), limit=D("9.901"))
    hit = c.observe(arm(fund), quote("9.999", asset=FUND), **NORMAL)
    assert request(hit)[1].limit == D("9.901")
    with pytest.raises(ValueError):
        c.observe(arm(), quote("9.999"), **NORMAL)
    with pytest.raises(ValueError):
        c.observe(arm(), quote(asset=FUND), **NORMAL)
    with pytest.raises(ValueError):
        c.observe(arm(fund), quote("9.9999", asset=FUND), **NORMAL)
    with pytest.raises(ValueError):
        request(replace(arm(), phase="triggered"))
    with pytest.raises(ValueError):
        quote(trade=at(10), received=at(9))
    with pytest.raises(ValueError):
        arm(at=at(10).replace(tzinfo=None))
    with pytest.raises(ValueError):
        arm(at=at(10)-timedelta(days=1))


@pytest.mark.parametrize("invalid", [
    {"trigger": D("10.001")}, {"limit": 9.9}, {"quantity": True}, {"quantity": 0},
    {"key": ""}, {"trigger": D("NaN")}, {"windows": ()}, {"windows": [(at(9), at(11))]},
    {"windows": ((at(10), at(10)),)}, {"windows": ((at(9), at(11)), (at(10), at(12)))},
    {"windows": ((at(10), at(10)+timedelta(days=1)),)},
])
def test_invalid_terms_or_monitoring_clock(invalid):
    with pytest.raises(ValueError):
        replace(RULE, **invalid)


def test_daily_evidence_never_implies_monitoring_time_or_execution():
    def flag(low, **kwargs):
        evidence = dict(active_before_open=True, **NORMAL) | kwargs
        return c.daily_touch(STOCK, trigger=D(10), low=low, **evidence)

    assert flag(D("10.01")) == "not_reached"
    assert flag(D("10")) == flag(D("9.01")) == "possible"
    assert flag(D("9"), active_before_open=False) == "unknown"
    assert flag(None) == flag(None, suspended=True) == "unknown"
    assert flag(D(9), invalidated=True) == "invalidated"
    with pytest.raises(ValueError):
        flag(D("9.999"))
    with pytest.raises(ValueError):
        flag(D("9"), active_before_open=1)
