from collections import Counter
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from app.backtest.engine import EquitySnapshot
from scripts.research import challenge_small_etf_mix as mix


@pytest.mark.parametrize("n, expected", [(756, 1), (757, 2), (2185, 73), (3177, 123)])
def test_complete_windows_use_the_prior_close_and_reset_peak(n, expected):
    indices = mix.windows(n)
    assert len(indices) == expected and indices[-1] == n-756
    assert indices == sorted(set(indices))
    values = [D(1000+i*7 % 173) for i in range(n+1)]
    values[0] = D(3000)
    path = mix.rolling(values)
    for i, (net, dd) in zip(indices, path, strict=True):
        sub = values[i:i+757]
        assert net == sub[-1]/sub[0]-1
        high, floor = sub[0], D()
        for v in sub[1:]:
            high = max(high, v)
            floor = min(floor, v/high-1)
        assert dd == floor
    assert mix.rolling_summary(path)["last_dd"] == path[-1][1]
    with pytest.raises(ValueError):
        mix.rolling([D(1)]*756)
    with pytest.raises(ValueError):
        mix.rolling([D(), *values])


def test_paired_signs_ties_and_counts():
    x = [(D(".10"), D("-.05")), (D(".05"), D("-.10"))]
    y = [(D(".02"), D("-.20")), (D(".05"), D("-.10"))]
    assert mix.paired(x, y) == dict(
        count=2, higher=1, shallower=1, both=1, median_net=D(".04"), median_dd=D(".075"),
    )
    with pytest.raises(ValueError):
        mix.paired(x, y[:1])


def test_shadow_recomputes_exposure_against_its_own_equity_and_preserves_source():
    source = Counter(pnl=D(), exposure=D(".125"))
    points = [EquitySnapshot(
        mix.m.MATCHED+timedelta(days=i), D(40000), D(10000), D(50000),
    ) for i in range(756)]
    stats, rolling = mix.shadow_account(points, source, True)
    assert stats["exposure"] == stats["legs"][mix.m.STOCK]["exposure"] == D(".20")
    assert source["exposure"] == D(".125")
    assert stats["month_ends"][-1] == 50000 and rolling == [(0, 0)]


def test_one_run_has_all_seven_books_and_same_trade_stock_shadow():
    m = mix.m
    days = [m.MATCHED+timedelta(days=i-60) for i in range(841)]
    bars = {}
    for s, first in zip(m.SYMBOLS, [4, 100, 3], strict=True):
        bars[s] = [
            SimpleNamespace(
                symbol=s, security_type="etf", adjust_type="none", is_suspended=False,
                trade_date=d, open=D(first), close=D(first)+D(i%first)/1000,
                limit_down=D(first)*D(".9"), limit_up=D(first)*D("1.1"), amount=D(10000000),
            )
            for i, d in enumerate(days)
        ]
    data = m.Market(days, bars, [])
    r = mix.one(data, m.inverse_risk(data), m.MATCHED, 0, "base")
    assert set(r["accounts"]) == set(m.RULES) | {"shadow"}
    eq, sh = r["accounts"]["equal"], r["accounts"]["shadow"]
    assert eq["legs"][m.STOCK]["pnl"] == sh["final"]-m.CASH
    assert eq["execution"]["no_next_session"] == 3
    assert sh["exposure"] == sh["legs"][m.STOCK]["exposure"]
    assert sh["month_ends"][-1] == sh["final"]
    assert sh["rolling"]["count"] == r["equal_minus"]["equity75"]["count"] == 3
    # The synthetic fixed band can invalidate a buy ceiling set on a higher prior close.
    assert all(v["orders"] == v["buy"]+v["sell"]+v["unfilled"] for v in eq["legs"].values())
    assert eq["legs"][m.BOND]["unfilled"] == 2
    assert eq["execution"]["blocked"] == 2 and eq["execution"]["superseded"] == 0
    assert eq["execution"]["reasons"] == {mix.book.OUTSIDE: 2}


def test_replay_requires_the_registered_weight_digest(monkeypatch):
    monkeypatch.setattr(mix.m, "verified", lambda: None)
    monkeypatch.setattr(mix.m, "inverse_risk", lambda d: None)
    monkeypatch.setattr(
        mix.m, "summary", lambda d, w: dict(mix.PROOF, inverse_sha256="different"),
    )
    with pytest.raises(ValueError, match="pre-registered"):
        mix.registered()
