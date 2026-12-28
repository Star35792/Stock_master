import json
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from scripts.research import challenge_small_etf_cadence as f

m, c = f.m, f.c


def synthetic():
    days = [m.MATCHED+timedelta(days=i-60) for i in range(860)]
    bars = {
        s: [SimpleNamespace(
            symbol=s, trade_date=d, security_type="etf", is_suspended=False, adjust_type="none",
            open=p, close=p, limit_down=p*D(".90"), limit_up=p*D("1.10"), amount=D("5000000"),
        ) for d in days]
        for s, p in zip(m.SYMBOLS, map(D, ("5", "130", "2")), strict=True)
    }
    data = m.Market(days, bars, [])
    weights = {
        d: (D(".10"), D(".55"), D(".10")) if i % 40 < 20 else m.FIXED["equal"]
        for i, d in enumerate(days)
    }
    return data, weights


def test_initial_orders_identical_and_rounding_report_keeps_cash():
    data, weights = synthetic()
    t = c.period(data, weights, m.MATCHED, "base")
    r = f.accounts(t, weights, 0, c.RULES)
    hold = r["hold"]
    assert hold["sizing"][m.BOND] == (D(".25"), D())
    assert hold["trades"] == hold["minimum"] == 2
    assert hold["commission"] == 10 and hold["friction"] == D("47.35")
    assert hold["minimum_extra"] == D("6.26")  # 10 - 1.88 - 1.86
    assert hold["final"] == m.CASH-hold["friction"] and hold["flat_days"] == 1
    assert hold["month_ends"][-1] == hold["final"]
    assert r["without_bond"]["exposure_by_fund"][m.BOND] == 0
    assert r["slow"]["trades"] < r["dynamic"]["trades"]
    # Paying fees reduces the next stock target from 2,500 to 2,400 shares.
    assert all(r[k]["trades"] == 3 for k in ("static", "static_slow"))
    assert r["static"]["friction"] == D("53.10")
    assert r["bond75"]["trades"] == 1


def test_prior_dynamic_proof_and_independent_shadow():
    data, weights = synthetic()
    t = c.period(data, weights, m.MATCHED, "base")
    p = c.schedule(t, weights, 2, c.DYNAMIC)
    raw = f.book.execute(p)
    legs, _ = f.book.reconcile(p, raw)
    control, _ = f.mix.account(raw.equity_curve, legs, True)
    control["execution"] = f.mix.audit(p, raw, control)
    old = json.loads(json.dumps(control, default=str))
    row = f.accounts(t, weights, 2, c.CORE, prior=old)["dynamic"]
    assert row["shadow"]["final"] == m.CASH+row["pnl"][m.STOCK]
    assert row["shadow"]["trades"] < row["trades"]
    assert "month_ends" not in row
    old["execution"]["event_sha256"] = "different"
    with pytest.raises(ValueError, match="changed"):
        f.accounts(t, weights, 2, c.CORE, prior=old)


def test_fresh_account_excludes_earlier_rights_and_values_unpaid_cash():
    data, weights = synthetic()
    i = 70
    days = data.days
    start, end = days[i], days[i+755]
    data.actions.extend([
        m.ResearchCashDividend(m.STOCK, *days[i-1:i+2], D(3)),
        m.ResearchCashDividend(m.STOCK, *days[i+754:i+757], D(".03")),
    ])
    t = c.period(data, weights, start, "delay", end)
    assert len(t.events) == 1
    p = c.schedule(t, weights, 0, c.HOLD)
    assert p.calendar == p.days and p.days[-1] == end
    history = f.book.execute(p)
    assert history.equity_curve[-1].dividend_receivable > 0
    assert history.equity_curve[0].cash == history.equity_curve[0].total_equity == 50000
    row, _ = f.replay(p, fresh=True)
    assert row["final"] == history.final_equity
    assert row["final"] == m.CASH+history.equity_curve[-1].dividend_receivable-row["friction"]
    assert "month_ends" not in row
    with pytest.raises(ValueError, match="different start"):
        f.new_cash(data, weights, "m", start, {"scenarios": {"m": {"windows": []}}})


def test_incompatible_first_lot_rejected(monkeypatch):
    data, weights = synthetic()
    tape = c.period(data, weights, m.MATCHED, "base")
    original = c.schedule

    def changed(t, w, offset, name):
        x = original(t, w, offset, name)
        if name == c.STATIC:
            x.signals[0] = replace(x.signals[0], target_weight=D())
        return x

    monkeypatch.setattr(c, "schedule", changed)
    with pytest.raises(ValueError, match="different first"):
        f.accounts(tape, weights, 0, c.CORE)
