"""Trading-age, monthly constraint, dated-entry, settlement and decision contracts."""

from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from scripts.research import (
    liquidity_exit_events as events,
    liquidity_exit_rules as rules,
    short_signal_panel as panel,
)
from tests.test_mixed_cash_account import DAYS, PICKS, S, environment

OK = panel.Evidence("bank", D(1), D(2), D(1), D(1), D(".5"), D(".25"))
COLD = OK._replace(ratio=D(1))


def example(name, *, cold=(), down=(), absent=(), refused=(), prices=None, fee="F", gaps=()):
    batch = environment()
    for i, px in (prices or {}).items():
        batch.inputs.quotes[S, DAYS[i]].close = D(px)
    for i in refused:
        batch.inputs.quotes[S, DAYS[i]].open = D(11 if i == 1 else 9)
    a = rules.build(name, 0, False, fee, batch.funds, DAYS, True)
    for i, d in enumerate(DAYS):
        trend = D(-1 if i in down else 1)
        value = COLD if i in cold else OK
        frame = panel.Close(
            d, tuple(PICKS[:1]) if i == 0 else (),
            {} if i in absent else {S: value._replace(m20=trend)}, {} if i in gaps else {S: trend},
        )
        views = rules.frames(frame)
        assert all(views[n].queue == views["L"].queue for n in rules.ARMS)
        a.step(batch.day(d), views[name])
    return a, a.record(fee)


def test_w_observes_five_closes_including_purchase_and_prior_dividend():
    a, r = example("W", cold=range(2, 9), prices={3: 9, 5: "9.91", 6: "9.90"})
    assert [s[1] for s in a.events if s[0] == "exit"] == [DAYS[6]]
    # The synthetic next-day band stays at 9 to 11 despite the lower preceding close.
    assert a.log[1][1] == DAYS[7] and a.log[1][-1] == "limit_outside_band"
    assert a.fills[-1][1] == DAYS[8] and r["exits"] == {"fade": 1}
    assert r["stock_gross"] == 50 and r["tax"] == 10
    assert r["final"] == D("50035.40")
    _, high = example("W", cold=(5,), prices={5: "9.99"})
    assert high["exits"] == {"end": 1}
    _, missing = example("W", cold=(5,), prices={5: "9.5"}, absent=(5,))
    assert missing["exits"] == {"end": 1}
    assert missing["audit"]["missing_amount"] == 1


def test_old_trend_trigger_precedes_w_and_sticky_sale_retries():
    a, r = example("W", cold=(5,), down=(4, 5), refused=(6, 7), prices={5: 9})
    assert a.fills[-1][1] == DAYS[8] and r["exits"] == {"trend": 1}
    assert r["audit"]["rejected_sales"] == 2
    assert [s[1] for s in a.events if s[0] == "exit"] == [DAYS[5]]


def test_j_only_delays_while_activity_is_confirmed_and_cannot_revoke_sale():
    a, r = example("J", down=(1, 2, 3, 4, 5, 6), absent=(5,), refused=(6,))
    assert a.fills[-1][1] == DAYS[7] and r["exits"] == {"trend": 1}
    assert r["audit"]["deferred_trend_days"] == 3
    _, revived = example("J", down=(1, 2), cold=(3, 4))
    assert revived["exits"] == {"end": 1}
    assert rules.trigger("J", 5, "trend", OK._replace(shock=None), D(5)) == "trend"


def test_missing_trend_interrupts_unconfirmed_but_ends_confirmed_deferral():
    a, r = example("J", down=(1, 2), gaps=(3,), absent=(3,))
    assert r["exits"] == {"trend": 1} and r["audit"]["deferred_trend_days"] == 1
    assert [s[1] for s in a.events if s[0] == "exit"] == [DAYS[3]]
    _, unconfirmed = example("J", down=(1, 3), gaps=(2,), absent=(2,))
    assert unconfirmed["exits"] == {"end": 1}


@pytest.mark.parametrize("name", rules.ARMS)
def test_no_policy_can_postpone_month_or_terminal_exit(name):
    for standard in ("end", "month"):
        assert rules.trigger(name, 1, standard, OK, D(-1)) == standard


@pytest.mark.parametrize("k", (1, 3, 5, 10, 15))
def test_capped_sales_start_on_correct_next_open_and_preserve_other_decisions(k):
    a, r = example("C"+str(k))
    assert a.fills[-1][1] == DAYS[5 if k == 3 else k+1]  # ex-date is closed to orders
    assert r["exits"] == {"cap": 1}
    assert a.fills[0] == example("L")[0].fills[0]
    assert r["audit"]["rejected_sales"] == int(k == 3)
    assert [s[1] for s in a.events if s[0] == "exit"] == [DAYS[k]]


def test_month_only_stays_in_weak_trend_and_keeps_unresolved_orders_visible():
    _, r = example("U", down=(1, 2), refused=(21, 22, 23))
    assert r["blocked"] and r["open_positions"][S][2] == "end"
    assert example("L", down=(1, 2))[1]["days_held"] == 2


@pytest.mark.parametrize("fee", ["F", "base", "stress"])
def test_event_path_reconciles_real_sell_open_and_action_retry(fee):
    batch = environment()
    days = [batch.day(d) for d in DAYS]
    result = events.paths(days, PICKS[0], fee)
    assert len(result["outcomes"]) == 20
    assert result["outcomes"][2] == result["outcomes"][3]
    assert result["outcomes"][2][0] == 4 and "3" in result["exceptions"]
    for k in rules.CAPS.values():
        trade, row = example("C"+str(k), fee=fee)
        assert result["outcomes"][k-1][1] == row["final"]-50000
        assert result["quantity"] == trade.fills[0][3]
    with pytest.raises(ValueError):
        events.exercise(days, DAYS, PICKS[0], 21, fee)


def test_failed_exits_are_not_zero_profit_and_rejected_buys_have_no_path():
    batch = environment()
    for d in DAYS[-3:]:
        batch.inputs.quotes[S, d].open = D(9)
    signals = [batch.day(d) for d in DAYS]
    got = events.paths(signals, PICKS[0], "F")
    assert got["outcomes"][-1] is None and got["exceptions"]["20"][0] == "unresolved"
    batch.inputs.quotes[S, DAYS[1]].open = D(11)
    blocked = events.paths([batch.day(d) for d in DAYS], PICKS[0], "F")
    assert blocked["status"].startswith("rejected") and "outcomes" not in blocked


def test_no_tail_inference_february_and_weekend_retry_buffer():
    first = date(2025, 1, 30)
    days = [d for i in range(50) if (d := first+timedelta(days=i)).weekday() < 5]
    j = events.window_end(days, 0)
    assert days[j] == date(2025, 2, 28)
    assert days[events.cap(j+1)+1] == date(2025, 2, 26)
    assert events.window_end(days[:j], 0) is None
    assert events.window_end(days, len(days)-1) is None
    assert events.window_end(days, 1) == days.index(date(2025, 3, 3))


def test_tail_census_matches_each_day_even_though_breadth_only_publishes_l(monkeypatch):
    monkeypatch.setattr(events.source, "header", lambda *_: {})
    monkeypatch.setattr(events, "rolling", lambda *_: [(0, list(DAYS))])
    monkeypatch.setattr(events, "paths", lambda *_: {"status": "no_order"})
    tape = {d: panel.Close(d, tuple(PICKS[:1]), {S: OK}, {S: D(1)}) for d in DAYS}
    doc = events.simulate(SimpleNamespace(tape=tape))
    assert doc["counts"]["L"] == doc["counts"]["ML"] == doc["counts"]["overlap"] == 1
    assert doc["counts"]["tail_L"] == doc["counts"]["tail_ML"] == len(DAYS)-1
