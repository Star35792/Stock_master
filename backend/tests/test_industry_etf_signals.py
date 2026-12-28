"""Synthetic ETF clocks, corporate actions, exact signals and execution isolation."""

from collections import Counter
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal as D, localcontext
from fractions import Fraction
from math import prod
from statistics import pstdev
from types import SimpleNamespace

import pytest

from scripts.ingest import industry_etf_market as market
from scripts.ingest.industry_etf_contract import Event, digest
from scripts.ingest.industry_etf_evidence import Receipt
from scripts.research import industry_etf_signals as sig

S = "512480.SH"


def _market(n=65):
    days = tuple(date(2020, 4, 1)+timedelta(days=i) for i in range(n))
    bars = {}
    for i, d in enumerate(days):
        c = D(1)+D(i % 7)/1000
        bars[S, d] = market.Bar(S, d, c, c, c, c, D(1000), c*1000)
    return SimpleNamespace(days=days, bars=bars, events={}, suspended=set(), listings={S: days[0]})


def _event(m, start=0, stop=1, kind="split", ratio="2", cash="0"):
    return Event(
        S, m.days[0], m.days[start], m.days[stop], None, D(cash), D(ratio),
        kind, "", "outcome", "plan",
    )


def _close(m, i, value):
    key = S, m.days[i]
    c = D(value)
    m.bars[key] = replace(m.bars[key], open=c, high=c, low=c, close=c)


def test_twenty_day_peak_nineteen_day_population_volatility_and_signed_rounding():
    with localcontext() as ctx:
        ctx.prec = 65
        gross = [Fraction(1)]*40+[Fraction(109, 100)]+[Fraction(1)]*18+[Fraction(99, 100)]
        c = sig._candidate(S, gross, prod(gross))
        expected = pstdev([D(0)]*18+[D("-0.01")]).quantize(D("1e-10"), rounding=ROUND_HALF_UP)
        assert c.volatility == expected and c.max_gain == D("0.0900000000")
        assert c.momentum == D("0.0791")
        assert c.z == (c.momentum/(expected*D(60).sqrt())).quantize(D("1e-8"), ROUND_HALF_UP)
        assert c.industry == "半导体" and c.symbol == S
        assert sig._rounded(Fraction(2749, 2048)-1) == D("0.3422851563")
        assert sig._rounded(1-Fraction(2749, 2048)) == D("-0.3422851563")
        assert sig._rounded(Fraction(49, 10**12)) == 0


def test_negative_peak_and_zero_volatility_do_not_manufacture_strength():
    gross = [Fraction(99, 100)]*59+[Fraction(98, 100)]
    c = sig._candidate(S, gross, prod(gross))
    assert c.max_gain == D("-0.01") and c.z < 0
    assert sig._candidate(S, [Fraction(1)]*60, Fraction(1)) is None
    with pytest.raises(ValueError, match="sixty"):
        sig._candidate(S, gross[:-1], prod(gross[:-1]))
    with pytest.raises(ValueError, match="19 complete"):
        sig._volatility(gross[:18])


def test_prefix_and_rolling_endpoint_do_not_use_future_observations():
    m = _market(66)
    initial = dict(sig._series(m, S, Counter()))
    assert list(initial) == list(m.days[60:])
    for i, day in enumerate(m.days[60:], 60):
        net = m.bars[S, day].close/m.bars[S, m.days[i-60]].close-1
        assert initial[day].momentum == net.quantize(D("1e-10"), ROUND_HALF_UP)
    m.events[S, m.days[64]] = _event(m, 63, 64)
    _close(m, 64, "0.502")
    _close(m, 65, "0.503")
    revised = dict(sig._series(m, S, Counter()))
    assert [revised[d] for d in m.days[60:64]] == [initial[d] for d in m.days[60:64]]
    assert revised[m.days[-1]] != initial[m.days[-1]]
    assert revised[m.days[-1]].max_gain < D("0.01")


def test_suspension_discards_chain_and_resumed_day_is_the_new_base():
    m = _market(123)
    gone = S, m.days[61]
    m.suspended.add(gone)
    with pytest.raises(ValueError, match="ambiguous suspended"):
        list(sig._series(m, S, Counter()))
    del m.bars[gone]
    m.events[S, m.days[62]] = _event(m, 60, 62)
    counts = Counter()
    assert list(dict(sig._series(m, S, counts))) == [m.days[60], m.days[122]]
    assert counts == {"warmup": 120, "candidates": 2, "suspended": 1}
    del m.bars[S, m.days[-1]]
    with pytest.raises(ValueError, match="missing"):
        list(sig._series(m, S, Counter()))


@pytest.mark.parametrize(("kind", "close", "ratio", "cash", "expected"), [
    ("split", "0.500", "2", "0", "1"),
    ("merge", "2.800", "0.35806260", "0", "1.00257528"),
    ("cash_dividend", "1.010", "1", "0.01", "1.020"),
])
def test_individual_unit_return_no_portfolio_rounding(kind, close, ratio, cash, expected):
    m = _market(2)
    _close(m, 1, close)
    event = _event(m, kind=kind, ratio=ratio, cash=cash)
    first, second = m.bars.values()
    assert sig._daily(second, first, event) == Fraction(expected)
    with pytest.raises(ValueError, match="chronology"):
        sig._daily(second, first, replace(event, announced_date=m.days[-1]))
    with pytest.raises(ValueError, match="chronology"):
        sig._daily(second, first, replace(event, split_ratio=D(0)))


def test_event_enters_only_its_sixty_periods():
    m = _market(63)
    base = dict(sig._series(m, S, Counter()))
    m.events[S, m.days[1]] = _event(m, kind="cash_dividend", ratio="1", cash="0.01")
    adjusted = dict(sig._series(m, S, Counter()))
    assert adjusted[m.days[60]].momentum > base[m.days[60]].momentum
    assert all(adjusted[d] == base[d] for d in m.days[61:])


def test_price_limits_use_previous_close_and_never_today_or_future():
    m = _market(3)
    _close(m, 0, "1.005")
    limits = sig._bands(m, [S])
    assert (S, m.days[0]) not in limits
    first = S, m.days[1]
    assert limits[first] == (D("1.106"), D("0.905"))
    _close(m, 1, "1.106")
    assert sig._bands(m, [S])[first] == limits[first]
    assert sig._audit(m, limits)["open_at_upper"] == 1
    _close(m, 1, "1.107")
    assert sig._bands(m, [S])[first] == limits[first]
    with pytest.raises(ValueError, match="contradict"):
        sig._audit(m, limits)
    with pytest.raises(ValueError, match="unknown"):
        sig._bands(m, ["588000.SH"])
    for invalid in ("-1", "0", "1.0001", "NaN", "Infinity"):
        with pytest.raises(ValueError, match="invalid fund price"):
            sig._limits(D(invalid))


def test_split_suspension_and_ex_day_bands_cannot_authorize_a_fill():
    m = _market(4)
    gone = S, m.days[1]
    del m.bars[gone]
    with pytest.raises(ValueError, match="not explained"):
        sig._bands(m, [S])
    m.suspended.add(gone)
    assert set(sig._bands(m, [S])) == {(S, m.days[3])}
    m.events[S, m.days[2]] = _event(m, 0, 2)
    _close(m, 2, "0.500")
    _close(m, 3, "0.510")
    limits = sig._bands(m, [S])
    assert set(limits) == {(S, m.days[3])}
    audit = sig._audit(m, limits)
    assert audit["events_withheld"][0]["resumed"] and audit["events_outside"] == 0
    assert not audit["official_daily_bands"] and audit["rate"] == "0.10"
    assert limits[S, m.days[3]] == (D("0.550"), D("0.450"))


def test_ex_dividend_reference_is_diagnostic_only():
    m = _market(2)
    m.events[S, m.days[1]] = _event(m, kind="cash_dividend", ratio="1", cash="0.35")
    assert not sig._bands(m, [S])
    audit = sig._audit(m, {})
    assert audit["events_withheld"][0]["reference"] == "0.650"
    assert audit["events_outside"] == 1
    with pytest.raises(ValueError, match="unsafe"):
        sig._audit(m, {(S, m.days[1]): (D("1.1"), D("0.9"))})


def test_public_market_identity_lineage_and_coverage(monkeypatch):
    m = _market()
    now = datetime(2026, 12, 27, tzinfo=UTC)
    m.receipts = (Receipt(S, "source", 1, 1, "raw", now, now),)
    m.evidence_sha256 = digest(market._strings(m.receipts))
    m.sha256 = digest({
        "version": market.VERSION, "days": list(map(str, m.days)),
        "listings": {S: str(m.days[0])}, "bars": market._strings(m.bars.values()),
        "events": [], "suspended": [],
    })
    m.research_only, m.pit_verified = True, False
    with pytest.raises(ValueError, match="calendar"):
        sig.signals(m)
    monkeypatch.setattr(sig, "check_days", lambda _: None)
    monkeypatch.setattr(sig, "SYMBOLS", (S,))
    monkeypatch.setattr(sig, "INDUSTRIES", {S: sig.INDUSTRIES[S]})
    monkeypatch.setattr(sig, "MARKET_SHA256", m.sha256)
    monkeypatch.setattr(sig, "SOURCE_HASH", digest([[S, "source", "raw"]]))
    panel, proof = sig.signals(m)
    assert list(panel) == list(m.days) and not panel[m.days[59]]
    assert proof["candidate_days"] == 5 and proof["first_signal"] == str(m.days[60])
    assert proof["price_limits"]["inferred"] == len(sig.bands(m)) == 64
    assert proof["research_only"] and not proof["pit_verified"]
    assert proof["signals_sha256"] == sig.signals(m)[1]["signals_sha256"]
    m.receipts = (replace(m.receipts[0], batch_id=2),)
    with pytest.raises(ValueError, match="receipt version"):
        sig.bands(m)
    m.receipts = (replace(m.receipts[0], batch_id=1),)
    _close(m, 2, "1.036")
    with pytest.raises(ValueError, match="changed ETF market"):
        sig.signals(m)
    m.bars[S, m.days[0]] = m.bars[S, m.days[1]]
    with pytest.raises(ValueError, match="key differs"):
        sig.bands(m)
