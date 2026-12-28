import json
from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from scripts.research import challenge_small_stock_market_budget as exposure

DAYS = [date(2025, 1, 6)+timedelta(days=i) for i in range(85)]


def test_future_observation_cannot_resize_prior_target_and_warmup_is_neutral():
    path = {d: D(100+i) for i, d in enumerate(DAYS)}
    before = exposure.budgets(path, DAYS)
    changed = exposure.budgets(path | {DAYS[-1]: D(1)}, DAYS)
    for name in exposure.ARMS:
        assert list(before[name].values())[:60] == [D(".50")]*60
        for d in DAYS[:-1]:
            assert before[name][d] == changed[name][d]
    assert before["trend"][DAYS[60]] > D(".5")
    assert changed["trend"][DAYS[-1]] < D(".5")
    assert changed["volatility"][DAYS[-1]] < D(".5")
    assert changed["combined"][DAYS[-1]] < changed["trend"][DAYS[-1]]
    for key in exposure.ARMS:
        assert exposure.allocation(list(path.values())[24:])[key] == before[key][DAYS[-1]]


def test_zero_volatility_and_no_malformed_or_missing_observations():
    path = dict.fromkeys(DAYS, D(10))
    assert exposure.allocation(list(path.values())) == dict.fromkeys(exposure.ARMS, D(".5"))
    for p in (D(0), D(-1), D("NaN"), float(10)):
        with pytest.raises(ValueError, match="invalid price"):
            exposure.budgets(path | {DAYS[3]: p}, DAYS)
    with pytest.raises(ValueError, match="calendar"):
        exposure.budgets(path, DAYS[:-1])
    with pytest.raises(ValueError, match="calendar"):
        exposure.budgets(path, DAYS[::-1])
    sub = [D(12)]*40+[D(10)]*21
    assert exposure.allocation(sub) == dict(trend=D(), volatility=D(1), combined=D(".50"))


def test_capture_has_a_signed_denominator_and_no_flat_month_in_either_group():
    row = dict(month_ends=["52500", "55125", "55125"], final="55125", total=".1025")
    prices = list(map(D, (100, 110, 99, 99)))
    report = exposure.monthly(row, prices)
    assert report["up"] == dict(count=1, ahead=0, capture=D(".5"))
    assert report["down"] == dict(count=1, ahead=1, capture=D("-.5"))
    assert report["months"] == 3 and report["positive"] == 2 and report["worst_twelve"] is None
    assert exposure.monthly({"blocked": "missing"}, prices) is None
    with pytest.raises(ValueError, match="unaligned"):
        exposure.monthly(row, prices[1:])
    with pytest.raises(ValueError, match="unaligned"):
        exposure.monthly(dict(row, total=".5"), prices)


def test_minimum_at_one_rate_does_not_imply_equal_fee_at_higher_rate():
    row = exposure.commission_check((D("19999.99"), D("20000"), D("24000")))
    assert row["commission"] == 15 and row["other_commission"] == 16
    assert row["maximum"] == 24000 and row["differing"] == 1
    assert exposure.commission_check(())["count"] == 0
    with pytest.raises(ValueError, match="turnover"):
        exposure.commission_check((D(0),))


def test_reference_drift_stops_before_gross_benchmark_read(monkeypatch):
    p = dict.fromkeys(DAYS, D(10))
    source = dict(
        calendar_sha256=exposure.replay.digest(DAYS), months=["2025-02-24"], market_sha256="a",
        status_sha256="b", decisions_sha256="c", schedule_sha256="d", initial_cash="50000",
        commission_rate=".00015", minimum_commission="5", fee_model="cost",
        phases=[
            dict(offset=i, first=str(DAYS[i]), accounts={
                mode: {"fixed50": {"total": "0"}} for mode in exposure.carry.MODES
            }) for i in range(20)
        ],
    )

    def prices(*, after_replay=False):
        assert not after_replay, "premature benchmark access"
        return p

    monkeypatch.setattr(exposure, "controls", prices)
    monkeypatch.setattr(exposure.risk, "read_archive", lambda *args: source)
    for mode in exposure.carry.MODES:
        live = json.loads(json.dumps(source))
        exposure.verify_control(live, source)
        live["phases"][10]["accounts"][mode]["fixed50"].update(total=".001")
        monkeypatch.setattr(exposure.carry, "run", lambda *a, item=live, **k: item)
        with pytest.raises(ValueError, match="drift"):
            exposure.run(None, None, None)
