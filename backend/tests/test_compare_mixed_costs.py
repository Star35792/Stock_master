"""Synthetic original archives. Dates and prices only exercise the audit contract."""

import json
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal as D, localcontext
from itertools import product

import pytest

from scripts.research import compare_mixed_costs as costs

orders, pairs, digest = costs.orders, costs.pairs, costs.digest
NAME = "inc_combo"
STOCK, FUND = "600001.SH", "512480.SH"


def _days(spans):
    output = []
    for start, end, n in spans:
        d = date.fromisoformat(start)
        output += [str(d+timedelta(days=i)) for i in range(n-1)] + [end]
    return output


def _render(data):
    return json.loads(json.dumps(data, default=str))


def _record(days, spans, offset, stress, models, *, trace, shares=500):
    """One simultaneous opening purchase of two assets, then hold at unchanged prices."""
    fees = dict.fromkeys(costs.account.FEES, D())
    cash = D(50000)
    fills, holdings, pnl = [], {}, []
    at, n = offset+1, len(days)
    held = []
    for s, qty, price in ((STOCK, shares, D("12.50")), (FUND, 2500, D("2.5000"))):
        q = models[stress].quote(orders.asset(s), date.fromisoformat(days[at]), "buy", price, qty)
        for k in fees:
            fees[k] += getattr(q, k)
        cash += q.cash_change
        holdings[s] = (qty, price)
        held.append(qty*price)
        pnl.append(-q.total_cost)
        fills.append((
            days[offset], days[at], s, qty, price, price, q.total_cost,
            q.cash_change, cash, "stored", False,
        ))
    final = cash+sum(held)
    total = final/D(50000)-1
    # One negative close-to-close return and all other days flat.
    row = dict(
        observations=n, final=final, total=total, drawdown=total, sharpe=-(D(252)/(n-1)).sqrt(),
        stock_pnl=pnl[0], fund_pnl=pnl[1], trades=2, declined=0,
        turnover=sum(held)/((50000*at+final*(n-at))/n), cash=cash, fees=fees,
        friction=sum(fees.values()), audit=dict(stock_trades=1, fund_trades=1),
        years=[dict(
            year=int(a[:4]), start=a, end=b, sessions=count,
            total=total if a <= days[at] <= b else D(),
        ) for a, b, count in spans],
        execution_sha256=digest(sorted(
            (days[at], s, qty, str(price.quantize(D(".001"))))
            for s, (qty, price) in holdings.items()
        )),
        holdings_sha256=digest(sorted((s, value[0]) for s, value in holdings.items())),
    )
    if trace:
        daily = [(days[0], D(50000), D(50000), D(), D(), D())]
        daily.extend((d, final, cash, *held, D()) for d in days[1:])
        row.update(
            trace=dict(daily=daily, fills=fills, holdings=holdings),
            equity_sha256=digest(_render([r[1] for r in daily])),
            fills_sha256=digest(_render(fills)),
        )
    return _render(row)


def _archive(models, days, data):
    windows, clocks = [], []
    for w, (ds, spans) in enumerate(zip(days, costs.report.YEARS, strict=True)):
        rows = []
        for i, stress in product(pairs.OFFSETS, pairs.FLAGS):
            traced = w in (0, 6) and not i and not stress
            path = _record(ds, spans, i, stress, models, trace=traced)
            for arm, freq, extra in product(sorted(costs.NAMES), pairs.INTERVALS, pairs.FLAGS):
                rows.append(dict(
                    name=arm, interval=freq, offset=i, supplemental=extra, stress=stress,
                    first_signal=ds[i], **path,
                ))
        windows.append(dict(
            start=ds[0], end=ds[-1], sessions=len(ds), calendar_sha256=digest(ds), accounts=rows,
        ))
        clocks.append([
            ds[0], ds[-1], len(ds), digest(ds), [ds[i] for i in pairs.OFFSETS],
            [(int(a[:4]), a, b, n) for a, b, n in spans],
        ])
    panel = {"sessions": 1440}
    return dict(
        version=costs.SOURCE, plan=costs.PLAN, research_only=True, ex_post=True,
        pit_verified=False, tradability_verified=False, survivorship_bias_resolved=False,
        data=data, issuer=dict(sha256=costs.base.PRICE_PROOF), book_version=costs.account.VERSION,
        fill_version=orders.VERSION, metrics=costs.report.metrics.VERSION,
        pairs_version=pairs.VERSION,
        names=sorted(costs.NAMES), offsets=list(pairs.OFFSETS), intervals=list(pairs.INTERVALS),
        capital="50000", costs=[model.contract() for model in models],
        batches=[dict(
            start=ds[0], end=ds[-1], sessions=len(ds), stock_universe=digest([]),
        ) for ds in (days[0][i:i+60] for i in range(0, len(days[0]), 60))],
        rules=dict(
            plan=costs.PLAN, tariff="legacy" if models == orders.TARIFFS else "huaxin",
            panel=panel, panel_sha256=digest(panel),
        ),
        continuous=windows[0], windows=windows[1:],
    ), digest(clocks)


@pytest.fixture(scope="module")
def sample():
    windows = [_days(span) for span in costs.report.YEARS[1:]]
    days = [sum(windows, []), *windows]
    data = {"common_calendar": digest(days[0])}
    old, clock = _archive(orders.TARIFFS, days, data.copy())
    new, other = _archive(orders.HUAXIN, days, data.copy())
    assert clock == other
    return old, new, clock, days


@pytest.fixture
def archives(sample, monkeypatch):
    old, new, clock, _ = sample
    monkeypatch.setattr(costs.report, "CLOCK", clock)
    monkeypatch.setattr(costs.panel, "INPUT_SHA", digest(old["data"]))
    return deepcopy((old, new))


def _row(source, i=0, *, extra=False, stress=False):
    return next(r for r in source["continuous"]["accounts"] if (
        r["name"], r["interval"], r["supplemental"], r["stress"], r["offset"]
    ) == (NAME, 60, extra, stress, i))


def _block(row):
    for k in list(row):
        if k not in ("name", "interval", "offset", "first_signal", "supplemental", "stress"):
            del row[k]
    row.update(blocked="synthetic settlement", completed_closes=10)


def test_both_full_cost_paths_and_static_commission_are_distinct(archives):
    old, new = archives
    new["continuous"]["accounts"].reverse()
    _row(new)["orders_sha256"] = "9"*64
    _row(old)["orders_sha256"] = "8"*64
    new["batches"][-1]["stock_universe"] = digest([STOCK])
    with localcontext(prec=4):
        report = costs.compare(old, new, NAME)
    assert report["different_universe_batches"] == 1 and not report["automatic_promotion"]
    assert report["legacy_fees_sha256"] == costs.report.FEES
    assert report["personal_fees_sha256"] == costs.report.PERSONAL_FEES
    assert len(report["windows"]) == 6
    for w, window in enumerate([report["continuous"], *report["windows"]]):
        assert window["window"] == w and len(window["by_settlement"]) == 4
        for layer in window["by_settlement"]:
            assert layer["paired"] == layer["same_fills"] == layer["same_holdings"] == 20
            assert layer["median_net_delta"] == layer["median_net_delta_same_fills"] == D("8.50")
            assert layer["median_commission_delta"] == layer["median_friction_delta"] == D("-8.50")
            assert layer["median_total_delta"] == layer["median_drawdown_delta"] == D(".00017")
            assert layer["median_turnover_delta"] < 0  # Larger denominator at equal turnover value.
            assert layer["median_trades_delta"] == layer["median_sharpe_delta"] == 0
            assert layer["triple"] == layer["changed_trades"] == 0
            assert layer["median_net_delta_changed_fills"] is None
        assert len(window["trace_zero"]) == (2 if w in (0, 6) else 0)
        for detail in window["trace_zero"]:
            assert detail["fixed_commission_saving"] == D("8.5")
            assert detail["legacy_commission"] == 10
            assert detail["fixed_personal_commission"] == D("1.5")
            assert detail["same_holdings"] and detail["same_fills"]
            assert detail["identical_trades"] == 2


def test_identity_does_not_follow_order_hash_or_trade_count(archives, sample):
    old, new = archives
    days = sample[-1][0]
    _row(new).update(_record(
        days, costs.report.YEARS[0], 0, False, orders.HUAXIN, trace=True, shares=400,
    ))
    for result in archives:
        _row(result)["orders_sha256"] = "a"*64
    window = costs.compare(old, new, NAME)["continuous"]
    layer = window["by_settlement"][0]
    assert layer["changed_fills"] == layer["changed_holdings"] == 1
    assert layer["changed_trades"] == 0 and layer["median_net_delta_changed_fills"] > D("8.5")
    trace = window["trace_zero"][0]
    assert not trace["same_fills"] and not trace["same_holdings"]
    assert trace["identical_trades"] == 1 and trace["fixed_commission_saving"] == D("8.5")


def test_intersection_requires_both_tariffs_and_both_stress_levels(archives):
    old, new = archives
    _block(_row(old, 0, stress=True))
    _block(_row(new, 3))
    _block(_row(new, 6, stress=True))
    _block(_row(old, 9))
    for i in pairs.OFFSETS:
        _block(_row(new, i, extra=True))
    window = costs.compare(old, new, NAME)["continuous"]
    for layer in window["by_settlement"][:2]:
        assert layer["offsets"] == list(range(12, 60, 3))
        assert layer["legacy_blocked"] == layer["personal_blocked"] == 1
    for layer in window["by_settlement"][2:]:
        assert layer["paired"] == 0 and layer["median_net_delta"] is None
    left, right = window["trace_zero"]
    assert not left["in_paired_offsets"] and left["same_fills"]
    assert right["personal_blocked"] and right["same_fills"] is None


def test_hash_is_signed_date_symbol_quantity_and_tick_not_cost(archives):
    raw = _row(archives[0])["trace"]["fills"]
    a, b = deepcopy(raw)
    a[5] = "12.50000"
    a[6:9] = [None]*3
    expected = costs.execution_sha256(raw)
    assert costs.execution_sha256([b, a]) == expected
    assert costs.holdings_sha256({STOCK: 500, FUND: 2500}) == _row(archives[0])["holdings_sha256"]
    for idx, value in ((1, "2024-11-14"), (2, "600002.SH"), (3, -500), (5, "12.51")):
        changed = a.copy()
        changed[idx] = value
        assert costs.execution_sha256([changed, b]) != expected
    with pytest.raises(ValueError):
        costs.execution_sha256([a, a])
    with pytest.raises(ValueError):
        costs.execution_sha256([a[:5]+["12.501"]])


def test_original_tariffs_data_and_panel_references_are_required(archives):
    old, new = archives
    with pytest.raises(ValueError):
        costs.compare(new, old, NAME)
    with pytest.raises(ValueError):
        costs.compare(dict(old, non_subscription={}), new, NAME)
    with pytest.raises(ValueError):
        costs.compare(old, dict(new, non_subscription=None), NAME)
    for k, value in (
        ("version", "adjusted"), ("plan", "another"), ("costs", old["costs"]),
        ("data", dict(new["data"], status="changed")), ("issuer", {"sha256": "x"}),
        ("rules", dict(new["rules"], tariff="legacy")),
        ("rules", dict(new["rules"], action="changed")),
        ("rules", dict(new["rules"], panel={"not": "verified"})),
        ("batches", [dict(new["batches"][0], changed=True), *new["batches"][1:]]),
        ("batches", new["batches"][:-1]),
    ):
        with pytest.raises(ValueError):
            costs.compare(old, dict(new, **{k: value}), NAME)


def test_corrupt_grid_dates_economics_or_trace_fail_closed(archives):
    old, new = archives
    row = _row(old)
    original = row.copy()
    for key, value in (
        ("offset", 3), ("declined", 1), ("first_signal", "2021-01-19"),
        ("fees", _row(new)["fees"]),
        ("trades", 8), ("turnover", "nan"), ("execution_sha256", "0"*64),
        ("holdings_sha256", "0"*64), ("fills_sha256", "0"*64), ("trace", {}),
    ):
        row[key] = value
        with pytest.raises(ValueError):
            costs.compare(old, new, NAME)
        row[key] = original[key]
    trace = row["trace"] = deepcopy(row["trace"])
    trace["fills"][0][1] = trace["daily"][3][0]
    row["fills_sha256"] = digest(trace["fills"])
    row["execution_sha256"] = costs.execution_sha256(trace["fills"])
    with pytest.raises(ValueError, match="unverified fill"):
        costs.compare(old, new, NAME)


def test_flat_equity_is_paired_but_has_no_sharpe(archives):
    old, new = archives
    row = _row(new, 3)
    row.update(
        final="50000", cash="50000", total="0", drawdown="0", sharpe=None, trades=0,
        years=[dict(part, total="0") for part in row["years"]], audit={},
        friction="0", turnover="0", fees=dict.fromkeys(costs.account.FEES, "0"),
        stock_pnl="0", fund_pnl="0", execution_sha256=digest([]), holdings_sha256=digest([]),
    )
    layer = costs.compare(old, new, NAME)["continuous"]["by_settlement"][0]
    assert layer["paired"] == layer["better_total"] == 20
    assert layer["changed_trades"] == 1 and layer["sharpe_paired"] == 19
    assert layer["triple"] == 0


def test_equal_executions_require_reconciled_net_and_fees(archives):
    old, new = archives
    row = _row(new, 3)
    row.update(fees=dict(row["fees"], commission="2.50"), friction=str(D(row["friction"])+1))
    with pytest.raises(ValueError, match="same executions"):
        costs.compare(old, new, NAME)
