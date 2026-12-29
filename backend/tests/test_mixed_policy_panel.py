from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from types import MappingProxyType, SimpleNamespace

import pytest

from scripts.research import mixed_policy_panel as daily


def stock(i, *, trend=D(".05")):
    return daily.stock.panel.Stock(
        f"600{i:03}.SH", str(i%3), i, i, True, D(500000)-i, D(".04"), trend,
        D(".03"), D(".02"), D(".01"), None, None, D(".4") if trend > 0 else D("-.4"),
    )


DAYS = [date(2026, 1, d) for d in (5, 6, 7)]
UNIVERSE = tuple(stock(i) for i in range(1, 21))


def test_prepared_closes_are_dated_verified_and_frozen():
    item = daily.prepare(DAYS[0], UNIVERSE, verify=True)
    assert len(item.values()) == 9 and item.signal.day == DAYS[0]
    assert item.signal.up60 == 20 and item.signal.n == 20
    assert len(item.original["income"]) == len(item.alternatives["steady"]) == 16
    with pytest.raises(TypeError):
        item.original["income"] = ()
    with pytest.raises(TypeError):
        item.alternatives["steady"] = ()
    assert all(x.source == k for k, seq in item.alternatives.items() for x in seq)


def test_daily_shortlists_and_timing_use_only_the_same_close():
    series = {d: daily.prepare(d, UNIVERSE) for d in DAYS}
    before = daily.evidence(DAYS, series)
    early = daily.evidence(DAYS[:2], dict(list(series.items())[:2]))
    series[DAYS[-1]] = daily.prepare(DAYS[-1], tuple(
        stock(i, trend=D("-.01")) for i in range(1, 21)
    ))
    after = daily.evidence(DAYS, series)
    assert early == daily.evidence(DAYS[:2], dict(list(series.items())[:2]))
    assert before["signals_sha256"] != after["signals_sha256"]
    assert before["counts"]["steady"] == 48 and after["counts"]["steady"] == 32
    assert before["shortlists"]["income"] != after["shortlists"]["income"]


@pytest.mark.parametrize("bad", ["date", "duplicate", "drop", "industry", "source", "order"])
def test_missing_or_corrupt_close_is_rejected(bad):
    series = {d: daily.prepare(d, UNIVERSE) for d in DAYS}
    d, close = DAYS[0], series[DAYS[0]]
    if bad == "order":
        series = dict(reversed(series.items()))
    elif bad == "date":
        series[d] = replace(close, signal=replace(close.signal, day=DAYS[1]))
    else:
        alts = dict(close.alternatives)
        head, *tail = alts["inc_round"]
        if bad == "drop":
            alts["inc_round"] = tuple(tail)
        elif bad == "duplicate":
            alts["inc_round"] = (tail[0], *tail)
        else:
            key = "industry" if bad == "industry" else "source"
            alts["inc_round"] = (replace(head, **{key: "other"}), *tail)
        series[d] = replace(close, alternatives=MappingProxyType(alts))
    with pytest.raises(ValueError):
        daily.evidence(DAYS, series)


def test_all_seven_parent_arms_are_reconciled_even_when_unused(monkeypatch):
    source = {"calendar_sha256": daily.digest(DAYS)}
    proof = daily.evidence(DAYS, {d: daily.prepare(d, UNIVERSE) for d in DAYS})
    ref = dict(panel=source, daily_counts=["eligible"], daily=[(str(d), [20]) for d in DAYS], arms={
        k: dict(after=proof["counts"][k], after_sha256=proof["shortlists"][k])
        for k in daily.stock.ARMS
    })

    def stream(h, emit, **kwargs):
        for day in h.days:
            emit(day, UNIVERSE)
        return source

    monkeypatch.setattr(daily, "SOURCE", daily.digest(source))
    monkeypatch.setattr(daily.prior, "PANEL", daily.digest(ref))
    monkeypatch.setattr(daily.prior, "third_control", lambda: {"rules": {"panel": ref}})
    monkeypatch.setattr(daily.stock.panel, "stream", stream)
    h = SimpleNamespace(days=DAYS)
    complete, evidence = daily.build(h)
    assert evidence == daily.evidence(DAYS, complete)
    ref["daily"][0][1][0] -= 1
    monkeypatch.setattr(daily.prior, "PANEL", daily.digest(ref))
    with pytest.raises(ValueError, match="timing breadth"):
        daily.build(h)
    ref["arms"]["rev"]["after"] += 1
    monkeypatch.setattr(daily.prior, "PANEL", daily.digest(ref))
    with pytest.raises(ValueError, match="original stock"):
        daily.build(h)
