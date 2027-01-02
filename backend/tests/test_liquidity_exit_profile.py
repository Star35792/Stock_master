"""Adversarial checks on event denominators, cash contributions and the matched sample."""

from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from scripts.research import (
    liquidity_exit_attribution as al,
    liquidity_exit_audit as audit,
    liquidity_exit_check as check,
    liquidity_exit_export as report,
    liquidity_exit_profile as profile,
)
from tests.test_liquidity_exit_rules import OK, S


def stock(i, symbol, side, daily, maximum=17, missing=(), activity="1"):
    values = [None if k in missing else [k, str(k*daily)] for k in range(1, maximum+1)]
    t = dict(
        status="filled", price="10", fee="1.02", quantity=100, outcomes=values,
        exceptions={str(k): ["unresolved"] for k in missing},
    )
    check.check_trial(t, maximum)
    return dict(
        i=i, symbol=symbol, cap=maximum, L=side != "ML", ML=side != "L",
        activity=activity*maximum, trials={"base": t},
    )


def test_daily_weights_are_independent_of_count_and_missing_dates_are_not_zero():
    src = [
        stock(0, "x", "both", 1), stock(0, "y", "L", 3, activity="?"),
        stock(0, "z", "ML", -1), stock(241, "w", "L", -1), stock(241, "v", "ML", 1),
        stock(720, "b", "L", 2), stock(720, "c", "ML", 1),
        stock(950, "m", "L", 80), stock(950, "n", "ML", 5, missing=(10,)),
        stock(951, "a", "both", 70, maximum=14),
    ]
    got = profile.summarize(src, "base")
    first, last = got["rows"][0], got["rows"][18]
    assert first["counts"]["L"] == 4 and first["counts"]["ML"] == 4
    assert first["counts"]["known"] == 3 and first["counts"]["overlap"] == 1
    assert first["series"]["L"]["level"]["avg"] == 10
    relative = first["series"]["L-ML"]["change"]
    assert relative["sizes"] == [1, 1, 0, 1, 0, 0]
    assert relative["ex4"] == 0 and relative["avg"] == D("3.3333")
    assert last["end"] == "H" and last["series"]["L-ML"]["change"]["avg"] == D("6.6667")
    assert got["coverage"]["ML"]["failed"] == 1 and got["coverage"]["L"]["too_short"] == 1
    extra = profile.early_coverage(src, "base")
    assert extra[1]["paired"]["days"] == 4 and extra[1]["solo"]["n"] == 5
    assert extra[1]["solo_n"] == 6
    assert extra[1]["relative"]["avg"] == D("12.50")
    raw, n = report.export.csv_bytes(profile.HEAD, profile.table({"base": got}))
    assert raw.startswith(b"\xef\xbb\xbf") and n == 63


def test_last_horizon_excludes_failed_exit_but_pairwise_tail_does_not_lose_other_dates():
    first, second, third = (
        stock(0, "a", "both", 1, maximum=15), stock(1, "b", "both", 2, missing=(17,)),
        stock(2, "c", "both", 8, missing=(16,)),
    )
    rows = profile.summarize([first, second, third], "base")["rows"]
    assert rows[0]["counts"]["days"] == 2
    assert rows[18]["series"]["L"]["change"]["avg"] == 80
    assert rows[19]["series"]["L"]["change"]["avg"] == 20
    assert rows[20]["series"]["L"]["change"]["n"] == 0
    assert rows[20]["series"]["L"]["change"].get("avg") is None


def test_descriptive_follow_on_returns_use_only_shared_dates_and_prior_readings():
    a, b = stock(0, "a", "both", 3), stock(0, "b", "L", 1)
    b["activity"] = "11110"+"1"*12
    other, lone = stock(0, "c", "L", 15, activity="?"), stock(2, "d", "both", -30)
    first, second, _ = profile.by_activity([a, b, other, lone], "base")
    assert first["counts"] == {"1": 2, "0": 1, "?": 1, "matched_1": 1, "matched_0": 1}
    assert first["changes"]["difference"]["avg"] == 100
    assert first["changes"]["difference"]["n"] == 1
    assert second["changes"]["difference"]["n"] == 0


def test_failure_and_retries_do_not_reset_the_clock_or_synthesize_a_profit():
    x = stock(0, "a", "both", 1)
    t = x["trials"]["base"]
    t["outcomes"][0] = t["outcomes"][1]
    with pytest.raises(KeyError):
        check.check_trial(t, 17)
    t["exceptions"]["1"] = ["ok"]
    check.check_trial(t, 17)
    got = profile.summarize([x], "base")
    assert got["coverage"]["L"]["delayed"] == 1
    assert got["rows"][1]["series"]["L"]["change"]["avg"] == 0
    t["outcomes"][-1] = (20, 20)
    with pytest.raises(ValueError, match="invalid sale"):
        check.check_trial(t, 17)
    t.clear()
    t["status"] = "no_order"
    check.check_trial(t, 17)
    assert profile.coverage([x], "base", "L")["no_purchase"] == 17
    with pytest.raises(ValueError, match="common sample"):
        profile.summarize([x], "base")


def test_matching_distinguishes_exit_date_cash_size_and_different_purchases():
    def t(s, net, qty=100, end=7):
        return dict(symbol=s, bought="d", quantity=qty, signal="p", entry=7,
                    sold=end, net=D(net), sessions=end, retries=0)
    a = [t("1", 100, end=8), t("2", 400, 200), t("3", -40)]
    b = [t("1", 150), t("2", 200), t("4", 70)]
    result = al.paired(a, b, 40)
    assert result["direct"] == -50 and result["changed"] == 1 and result["adjusted"] == 200
    assert result["other"] == 90 and result["added"] == -40 and result["removed"] == 70
    assert len(result)+4 == len(al.PAIR_HEAD)
    with pytest.raises(ValueError, match="unattributed"):
        al.paired(a, b, 0)
    with pytest.raises(ValueError, match="duplicate"):
        al.paired(a+a, b, 0)


def test_opening_gap_cost_tax_and_dividend_reconcile_across_two_blocks():
    dates = ["2025-03-03", "2025-03-04", "2025-03-05", "2025-03-06"]
    m = SimpleNamespace(
        dates=[""]*237+dates+[""]*1199, index={d: k for k, d in enumerate(dates, 237)},
        bars={(S, d): (D(x), D(x), D(100)) for d, x in zip(dates, (10, 10, 9, 11), strict=True)},
        actions={(S, dates[2]): [("cash_dividend", D(".10"), 0)]}, halts=set(),
    )
    costs, asset = check.sim.check.tariff("F"), check.run.venue.asset(S)
    buy = costs.quote(asset, date.fromisoformat(dates[1]), "buy", D(10), 100)
    sale = costs.quote(asset, date.fromisoformat(dates[3]), "sell", D(11), 100)
    net = buy.cash_change+sale.cash_change+8
    t = dict(bought=dates[1], sold=dates[3], symbol=S, net=net, quantity=100, sold_quantity=100,
             entry=10, sale=11, fees=dict(buy=buy.total_cost, sell=sale.total_cost), tax=2)
    ages = defaultdict(Counter)
    al.record_age(ages, m, "F", t, [D(), D(-90)], D(200))
    assert ages[1]["net"] == -buy.total_cost
    assert ages[2][0] == -90 and ages[2][1] == 198-sale.total_cost
    assert ages[2]["net"] == net+buy.total_cost
    entry = dict(symbol=S, i=0, trials={"F": dict(
        status="filled", price=10, quantity=100, fee=buy.total_cost,
        outcomes=[(2, net), (2, net)],
    )})
    assert audit.reprice(m, entry, "F", dates) == 2
    entry["trials"]["F"]["outcomes"][1] = (2, net+1)
    with pytest.raises(ValueError, match="two net"):
        audit.reprice(m, entry, "F", dates)
    assert al.active(OK) and not al.active(OK._replace(shock=None))
