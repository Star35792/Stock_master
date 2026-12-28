import json
from contextlib import nullcontext
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal as D
from hashlib import sha256
from itertools import product
from types import SimpleNamespace

import pytest

from scripts.research import compare_mixed_index as bench

DAYS = [date(2021, 1, 18) + timedelta(days=i) for i in range(5)]
# Cash, stock, ETF, and unsettled cash. The final receivable remains in equity.
BALANCES = [
    (50000, 0, 0, 0), (20000, 10000, 15000, 5000), (10000, 20000, 19000, 3000),
    (47000, 0, 0, 3000), (50000, 0, 0, 1000),
]


def account(days=DAYS, balances=BALANCES):
    net = [D(sum(r)) for r in balances]
    held = [D(r[1]+r[2]) for r in balances]
    daily = [[str(d), str(v), *map(str, r)] for d, v, r in zip(days, net, balances, strict=True)]
    report = bench.metrics.summarize(days, net, held)
    fund_share = sum(D(r[2])/v for r, v in zip(balances, net, strict=True))/len(days)
    stock, fund = dict(receivable="0"), dict(receivable=daily[-1][-1])
    row = dict(
        name="old", interval=20, offset=0, stress=False, supplemental=False,
        first_signal=str(days[0]), **report, stock_actions=bench._digest(stock),
        fund_actions=bench._digest(fund), equity_sha256=bench._digest(net),
        stock_exposure=report["exposure"]-fund_share, fund_exposure=fund_share,
        stock_pnl=net[-1]-bench.CAPITAL, fund_pnl="0", cash=daily[-1][2],
        trace=dict(stock=stock, fund=fund, holdings={}, daily=daily),
        audit=dict(
            stock_days=sum(bool(r[1]) for r in balances),
            fund_days=sum(bool(r[2]) for r in balances),
            mixed_days=sum(bool(r[1] and r[2]) for r in balances),
        ),
    )
    return json.loads(json.dumps(row, default=str))


def test_weights_lag_one_close_exclude_receivables_and_include_both_sleeves():
    row = account()
    _, weights = bench._trace(row, DAYS)
    assert weights == [0, D(".50"), D(".75"), 0]
    returns = list(map(D, ("1", "-.5", "1", "-.5")))
    report = bench._account(row, DAYS, returns, {"total": D(0)})
    expected = list(map(D, [50000, 50000, 37500, 65625, 65625]))
    metrics = bench.metrics.summarize(DAYS, expected, [D(0)]*5)
    assert report["mean_lag"] == D(".3125")
    assert report["lagged"]["flat_intervals"] == 2
    for k in ("total", "sharpe", "cagr", "worst_day_date", "drawdown", "sharpe_2pct"):
        assert report["lagged"][k] == metrics[k]
    assert report["excess"] == D("-.2925") and report["full_excess"] == D(".02")
    assert report["drawdown_delta"] == D(50000)/52000-1+D(".25")
    assert not report["double"]


@pytest.mark.parametrize("field", ["day", "short", "negative", "equity", "mix", "first", "due",
                                   "holding", "path", "sharpe", "profit", "nonfinite", "float"])
def test_trace_rejects_drift_even_if_equity_alone_did_not_change(field):
    row = account()
    trace = row["trace"]
    daily = trace["daily"]
    if field == "day":
        daily[1][0] = daily[0][0]
    elif field == "short":
        daily.pop()
    elif field == "negative":
        daily[1][2:4] = ["30001", "-1"]
    elif field == "equity":
        daily[2][1] = "52000.01"
    elif field == "mix":
        daily[1][3:5] = ["15000", "10000"]
    elif field == "first":
        daily[0][2], daily[0][-1] = "49000", "1000"
    elif field == "due":
        daily[-1][2], daily[-1][-1], row["cash"] = "51000", "0", "51000"
    elif field == "holding":
        trace["holdings"]["512480.SH"] = [100, "1"]
    elif field == "path":
        row["equity_sha256"] = ""
    elif field == "sharpe":
        row["sharpe"] = "999"
    elif field == "profit":
        row["fund_pnl"] = "0.01"
    else:
        daily[1][3] = 1.0 if field == "float" else "Infinity"
    with pytest.raises(ValueError):
        bench._trace(row, DAYS)


def archive():
    span = (date(2026, 12, 25)-DAYS[0]).days
    days = [DAYS[0]+timedelta(days=i*span//1439) for i in range(1440)]
    levels = {d: D(100+i//240) for i, d in enumerate(days)}

    def window(ds, traced):
        rows = [
            dict(
                name=name, interval=n, offset=i, supplemental=s, stress=t,
                first_signal=str(ds[i]), blocked="missing settlement", completed_closes=0,
            )
            for name, n, i, s, t in product(
                bench.ranks.NAMES, (20, 60), range(0, 60, 3), (False, True), (False, True),
            )
        ]
        if traced:
            rows[0] = account(ds, [BALANCES[0]]*len(ds))
        return dict(
            start=str(ds[0]), end=str(ds[-1]), calendar_sha256=bench._digest(ds),
            sessions=len(ds), accounts=rows,
        )

    result = dict(
        version="mixed_paired_1440_v1", research_only=True, ex_post=True, pit_verified=False,
        tradability_verified=False, survivorship_bias_resolved=False,
        plan=bench.pairs.PLAN, names=list(bench.ranks.NAMES), metrics=bench.metrics.VERSION,
        pairs_version=bench.pairs.VERSION, capital="50000",
        data=dict(common_calendar=bench._digest(days)), continuous=window(days, True),
        windows=[window(days[i:i+240], i == 1200) for i in range(0, 1440, 240)],
    )
    return result, levels


def test_seven_calendars_skip_overnight_boundary_moves_only_for_cash_resets(monkeypatch):
    result, levels = archive()
    source = sha256(bench.index.canonical(result)).hexdigest()
    monkeypatch.setattr(bench, "SOURCE", source)
    monkeypatch.setattr(bench, "_history", lambda: levels)
    report = bench.compare(result)
    assert report["source_sha256"] == source
    assert report["continuous"]["full"]["total"] == D(".05")
    assert report["continuous"]["full"]["mean_weight"] == 1
    assert report["continuous"]["full"]["intervals"] == 1439
    for w in report["windows"]:
        assert w["full"]["total"] == w["full"]["drawdown"] == 0
        assert w["full"]["sharpe"] is None and w["full"]["intervals"] == 239
    assert all(not w["accounts"] for w in report["windows"][:-1])
    for w in (report["continuous"], report["windows"][-1]):
        assert w["comparable"] == 1 and w["blocked"] == 43
        assert len(w["accounts"]) == 44
        assert w["accounts"][0]["mean_lag"] == w["accounts"][0]["excess"] == 0
        assert w["accounts"][0]["lagged"]["sharpe"] is None
        assert all("excess" not in row for row in w["accounts"][1:])
        assert all(not r["stress"] and r["offset"] == 0 for r in w["accounts"])
    assert "daily" not in json.dumps(report, default=str)
    assert sha256(bench.index.canonical(result)).hexdigest() == source
    result["continuous"]["accounts"][0]["total"] = "0.1"
    monkeypatch.setattr(bench, "_history", lambda: pytest.fail("unbound result read market"))
    with pytest.raises(ValueError, match="archive"):
        bench.compare(result)


def test_calendar_gaps_grid_and_unexpected_trace_fail_closed():
    result, levels = archive()
    original = result["windows"][-1]
    days = list(levels)[-240:]
    missing = levels.copy()
    missing.pop(days[120])
    with pytest.raises(ValueError, match="calendar"):
        bench._window(original, days, missing, traced=True)
    with pytest.raises(ValueError, match="coverage"):
        bench._window(original, days, levels, traced=False)
    changed = deepcopy(original)
    del changed["accounts"][0]["trace"]
    with pytest.raises(ValueError, match="coverage"):
        bench._window(changed, days, levels, traced=True)
    changed = deepcopy(original)
    changed["accounts"][1]["first_signal"] = str(days[3])
    with pytest.raises(ValueError, match="signal"):
        bench._window(changed, days, levels, traced=True)
    changed["accounts"][1] = changed["accounts"][0]
    with pytest.raises(ValueError, match="duplicate"):
        bench._window(changed, days, levels, traced=True)


@pytest.mark.parametrize("gap", [False, True])
def test_only_verified_read_only_service_is_used_and_connection_is_closed(monkeypatch, gap):
    calls = []
    engine = SimpleNamespace(dispose=lambda: calls.append("dispose"))

    def connect(url, *, connect_args, hide_parameters):
        assert url.startswith("duckdb:///") and hide_parameters
        assert connect_args == {"read_only": True}
        calls.append("connect")
        return engine

    def history(db):
        assert db is engine
        calls.append("verify")
        if gap:
            raise ValueError("missing total return")
        return {}, {DAYS[0]: D("101")}

    monkeypatch.setattr(bench.settings, "metadata_db_path", __file__)
    monkeypatch.setattr(bench, "create_engine", connect)
    monkeypatch.setattr(bench, "Session", nullcontext)
    monkeypatch.setattr(bench.index, "verified_history", history)
    with pytest.raises(ValueError, match="missing total return" if gap else "lineage"):
        bench._history()
    assert calls == ["connect", "verify", "dispose"]
