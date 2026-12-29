"""Fixed ETF receipts in memory. Prices and volumes constructed at whole-yuan turnover."""

import json
from dataclasses import replace
from datetime import timedelta
from decimal import Context, Decimal as D, Inexact, localcontext
from fractions import Fraction as F

import pytest

from scripts.research import industry_liquidity as study
from tests.test_industry_rotation import A, B, C, _event, _market, _pin


def sample(n=20):
    m = _market(n)
    for symbol in study.contract.SYMBOLS:
        for i, day in enumerate(m.days):
            key = symbol, day
            price = D(100+i)
            volume = D(100-i if symbol == B else 100+i)
            m.bars[key] = replace(m.bars[key], open=price, high=price, low=price, close=price,
                                  volume=volume, amount=volume*price)
    return m


def report(monkeypatch, m, index=-1):
    return study.snapshot(_pin(monkeypatch, m), m.days[index])


def test_term_differences_and_negative_correlations_at_one_close(monkeypatch):
    m = sample()
    with localcontext(prec=4) as ctx:
        ctx.traps[Inexact] = True
        data = report(monkeypatch, m)
    assert data["status"] == "ok" and data["denominator"] == 12 and data["benchmark"] is None
    assert data["research_only"] and data["ex_post"] and data["diagnostic_only"]
    assert not data["execution_eligible"] and not data["pit_verified"]
    assert not data["survivorship_bias_resolved"]
    assert data["windows"]["20"]["start"] == str(m.days[0])
    assert data["windows"]["11"]["start"] == str(m.days[-11])
    assert data["windows"]["5"]["start"] == str(m.days[-5])
    short = data["windows"]["5"]["results"][0]
    term = data["windows"]["11"]["results"][0]
    volume = data["windows"]["20"]["results"]
    with localcontext(Context(prec=36)):
        assert D(short["volume_std_units"]) == D("2.5").sqrt()
        amounts = [D(i*i) for i in range(115, 120)]
        assert D(short["amount_std_cny"]) == (
            sum((x-sum(amounts)/5)**2 for x in amounts)/4
        ).sqrt()
        assert D(term["return_10"]) == D(10)/109 and D(term["return_5"]) == D(5)/114
        assert D(term["term_spread"]) == D(595)/(109*114)
    assert [r["negative_price_volume_correlation"] for r in volume[:2]] == ["-1", "1"]


def test_two_share_changes_and_cash_do_not_fabricate_price_volume_spikes(monkeypatch):
    m = _market(20)
    for symbol in study.contract.SYMBOLS:
        for i, price, volume in [(-4, "0.5", "200"), (-3, "1", "100"), (-2, "0.9", "100")]:
            for d in m.days[i:]:
                p = D(price)
                m.bars[symbol, d] = replace(m.bars[symbol, d], open=p, high=p, low=p, close=p,
                                            volume=D(volume), amount=p*D(volume))
        _event(m, symbol, -4, "split", ratio="2")
        _event(m, symbol, -3, "merge", ratio="0.5")
        _event(m, symbol, -2, "cash_dividend", cash="0.1")
    data = report(monkeypatch, m)
    assert data["status"] == "partial"
    windows = data["windows"]
    assert windows["20"]["status"] == "blocked" and windows["20"]["reason"] == "constant_series"
    for r in windows["20"]["results"]:
        assert r["constant_fields"] == ["total_return_level", "volume"]
        assert r["negative_price_volume_correlation"] is None
    assert all(r["volume_std_units"] == "0" for r in windows["5"]["results"])
    assert all(D(r["amount_std_cny"]) > 0 for r in windows["5"]["results"])
    assert all(r["term_spread"] == "0" for r in windows["11"]["results"])


def test_constant_volume_does_not_drop_a_member_or_hide_the_rest(monkeypatch):
    m = sample()
    for d in m.days:
        b = m.bars[A, d]
        m.bars[A, d] = replace(b, volume=D(100), amount=b.close*100)
    data = report(monkeypatch, m)
    long = data["windows"]["20"]
    assert long["status"] == "partial" and len(long["results"]) == 12
    assert long["results"][0]["constant_fields"] == ["volume"]
    assert long["results"][1]["negative_price_volume_correlation"] == "1"


@pytest.mark.parametrize("n", [1, 4, 5, 10, 11, 19, 20])
def test_exact_window_shortfalls_without_variable_windows(monkeypatch, n):
    data = report(monkeypatch, sample(), n-1)
    assert data["status"] == ("blocked" if n < 5 else "partial" if n < 20 else "ok")
    for key, item in data["windows"].items():
        assert item["shortfall"] == max(int(key)-n, 0)
        assert len(item["results"]) == (12 if n >= int(key) else 0)


@pytest.mark.parametrize("suspended", [True, False])
def test_disruption_blocks_only_the_containing_complete_basket(monkeypatch, suspended):
    m = sample()
    key = C, m.days[-11]
    del m.bars[key]
    if suspended:
        m = replace(m, suspended=frozenset({key}))
    data = report(monkeypatch, m)
    assert data["status"] == "partial" and data["windows"]["5"]["status"] == "ok"
    for k in ("11", "20"):
        row = data["windows"][k]
        assert row["status"] == "blocked" and not row["results"] and row["shortfall"] == int(k)-10
        assert row["gaps"][0]["suspended" if suspended else "missing"] == [C]


def test_newer_and_older_data_cannot_change_observation_values(monkeypatch):
    m = sample(23)
    before = report(monkeypatch, m, 20)
    for date in (m.days[0], m.days[21]):
        b = m.bars[A, date]
        m.bars[A, date] = replace(b, volume=D(999), amount=b.close*999)
    after = report(monkeypatch, m, 20)
    assert before["windows"] == after["windows"]
    assert before["market_sha256"] != after["market_sha256"]
    assert before["diagnostics_sha256"] == after["diagnostics_sha256"]


@pytest.mark.parametrize("field,value", [
    ("volume", D("0")), ("amount", D("1.5")), ("volume", "100"), ("amount", D("NaN")),
])
def test_invalid_market_quantities_are_rejected(monkeypatch, field, value):
    m = sample()
    key = C, m.days[-1]
    m.bars[key] = replace(m.bars[key], **{field: value})
    with pytest.raises(ValueError, match="invalid ETF volume"):
        report(monkeypatch, m)


def test_precision_near_rounding_boundary_and_extreme_scales():
    x = list(map(F, range(1, 21)))
    study_value = study._correlation(x, [*x[:-1], F(1)])
    assert study_value["negative_price_volume_correlation"] == (
        "-0.738665133864739460933716975732494326"
    )
    midpoint = F(10**36+5, 10)
    for power in (-100, 0, 100):
        unit = F(10)**power
        for delta in (-1, 0, 1):
            exact = midpoint**2 + F(delta, 10**70)
            actual = study._root(exact * unit**2)
            assert F(actual) == unit * (10**35 + (delta >= 0))


def test_basket_cannot_shrink_even_if_receipts_are_still_pinned(monkeypatch):
    m = _pin(monkeypatch, sample())
    monkeypatch.setattr(study.contract, "SYMBOLS", study.contract.SYMBOLS[:-1])
    with pytest.raises(ValueError, match="unexpected fixed ETF basket"):
        study.snapshot(m, m.days[-1])


def test_cli_rejects_tampered_inputs_and_unavailable_archive(monkeypatch, capsys):
    m = _pin(monkeypatch, sample())
    monkeypatch.setattr(study.market, "load_market", lambda: m)
    args = ["--as-of", str(m.days[-1])]
    assert study.main(args) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ok"
    del m.bars[A, m.days[-1]]
    assert study.main(args) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "unverified_market_inputs"

    def unavailable():
        raise OSError("private location")

    monkeypatch.setattr(study.market, "load_market", unavailable)
    assert study.main(args) == 1
    text = capsys.readouterr().out
    assert "private" not in text and json.loads(text)["reason"] == "archive_read_failed"
    assert study.main(["--as-of", str(m.days[-1]+timedelta(days=1))]) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "outside_frozen_calendar"
