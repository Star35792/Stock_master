from datetime import date, timedelta
from decimal import Decimal as D
from statistics import mean, pstdev, stdev
from types import SimpleNamespace as Row

import pytest

from scripts.research import measure_main_board_sharpe as sr


def sample(n):
    equity = [sr.CASH]
    for i in range(1, n):
        equity.append(equity[-1] + (0 if i < 60 else (i*17 % 13)-5))
    return equity


@pytest.mark.parametrize("n", [240, 2210])
def test_moments_first_zero_stubs_and_autocovariances(n):
    values = sample(n)
    ends = [*range(12, n-1, 21), n-1]
    summary = sr.metrics(values, ends)
    daily = [D(), *(b/a-1 for a, b in zip(values[:-1], values[1:], strict=True))]
    mu = mean(daily)
    assert abs(summary["sharpe"]-mu/pstdev(daily)*D(252).sqrt()) < D("1e-13")
    assert abs(summary["sharpe_2pct"]-(mu-D(".02")/252)*D(252).sqrt()/pstdev(daily)) < D("1e-20")
    assert abs(summary["sample"]-mean(daily[1:])*D(252).sqrt()/stdev(daily[1:])) < D("1e-20")
    monthly = [values[ends[k]]/values[ends[k-1]]-1 for k in range(1, len(ends)-1)]
    assert summary["full_months"] == len(monthly)
    assert abs(summary["monthly"]-mean(monthly)*D(12).sqrt()/stdev(monthly)) < D("1e-20")
    assert summary["observations"] == n and abs(summary["daily_mean"]-mu) < D("1e-20")
    lrv = pstdev(daily)**2
    for k in range(1, 21):
        cov = sum((daily[i]-mu)*(daily[i-k]-mu) for i in range(k, n))/n
        lrv += 2 * cov * (1-D(k)/21)
    assert abs(summary["bartlett"]-mu*(D(252)/lrv).sqrt()) < D("1e-20")


def test_cash_is_a_valid_return_with_no_sharpe_and_blocked_is_separate():
    result = sr.metrics([sr.CASH]*221, list(range(0, 221, 20)))
    assert result["annual_vol"] == result["total"] == result["drawdown"] == 0
    for field in ("sharpe", "sample", "bartlett", "sharpe_2pct", "monthly"):
        assert result[field] is None
    assert sr.ledger([], [], {"blocked": "gap"}) == {"blocked": "gap"}
    with pytest.raises(ValueError, match="ambiguous"):
        sr.ledger([], [], {"blocked": "gap", "total": 0})
    with pytest.raises(ValueError, match="positive"):
        sr.metrics([sr.CASH]*240, [3, 10, 200])
    with pytest.raises(ValueError, match="lag"):
        sr.bartlett([D(1)], 1)


def test_ledger_requires_identical_path_month_ends_net_and_drawdown():
    days = [date(2021, 3, 5)+timedelta(days=i) for i in range(240)]
    values = sample(len(days))
    points = [
        Row(trade_date=d, cash=q, market_value=D(), total_equity=q)
        for d, q in zip(days, values, strict=True)
    ]
    item = dict(
        equity_sha256=sr.replay.digest(values), final=values[-1],
        month_ends=[values[i] for i in sr.carry.month_ends(days)],
        **sr.attribution.describe(values),
    )
    assert sr.ledger(points, days, item)["sharpe"] > 0
    for k, v in (
        ("equity_sha256", "different"), ("final", 1), ("month_ends", []),
        ("total", 1), ("drawdown", 1),
    ):
        with pytest.raises(ValueError, match="changed|mismatch"):
            sr.ledger(points, days, item | {k: v})


def test_partial_history_rejected_before_estimation():
    archive = {"design": {"sources": []}, "periods": {"recent": {"accounts": []}}}
    study = sr.Audit(archive)
    with pytest.raises(ValueError, match="different dates"):
        study.advance(None, None, None, {}, [], [date(2023, 1, 4)], 0)
    assert len(sr.accounts(None)) == 1200
