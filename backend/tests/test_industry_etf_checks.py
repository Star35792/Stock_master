"""Small synthetic controls, isolated from the actual ETF archive and stock accounts."""

import json
from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from scripts.ingest.industry_etf_contract import Event
from scripts.ingest.industry_etf_market import Bar
from scripts.research import industry_etf_checks as checks

sig = checks.signals
S = "512200.SH"
DAYS = tuple(map(date.fromisoformat, (
    "2025-12-30", "2025-12-31", "2026-01-05", "2026-01-06",
    "2026-01-07", "2026-06-30", "2026-07-01",
)))


def _sample(symbols=(S,)):
    bars = {
        (s, day): Bar(s, day, D(1), D(1), D(1), D(1), D(100), D(100))
        for s in symbols for day in DAYS
    }
    m = SimpleNamespace(
        bars=bars, events={}, days=DAYS, listings=dict.fromkeys(symbols, DAYS[0]),
        suspended=set(), sha256="market", evidence_sha256="receipts",
    )
    panel = {day: {
        s: sig.Candidate(s, sig.INDUSTRIES[s], D(1), D(1), D(1), D(1)) for s in symbols
    } for day in DAYS}
    return m, panel


def _event(i, *, ratio="1", cash="0", paid=None):
    r = D(ratio)
    return Event(
        S, DAYS[0], DAYS[i-1], DAYS[i], paid, D(cash), r,
        "split" if r > 1 else "merge" if r < 1 else "cash_dividend",
        "ceiling" if r < 1 else "exact", "outcome", "plan",
    )


def _profile(m, panel, days=DAYS):
    return checks._profile(m, panel, sig._bands(m, [S]), S, days, days[0])


def test_exact_slot_and_fee_assumptions():
    asset = checks.CashInstrument(S, "domestic_equity_etf", "test")
    bands, amounts = checks._plan(asset, DAYS[0], D("56.773"))
    assert bands == (D("62.450"), D("51.096"))
    assert amounts == {
        "commission": D("6250.00"), "base": D("6259.37"), "stress": D("6281.48"),
    }
    assert checks._plan(asset, DAYS[0], D("56.774"))[1]["commission"] == D("6250.10")
    old = checks._plan(asset, date(2021, 7, 16), D("56.773"))[1]
    assert old["base"] == amounts["base"] and old["stress"] == D("6281.51")
    with pytest.raises(ValueError, match="auction reference"):
        checks._plan(asset, DAYS[0], D("56.7731"))


def test_cheaper_next_open_cannot_retroactively_fund_a_lot():
    m, panel = _sample()
    first, second = DAYS[:2]
    m.bars[S, first] = replace(m.bars[S, first], close=D("56.774"))
    m.bars[S, second] = replace(m.bars[S, second], open=D("51.097"))
    panel[second].clear()
    row = _profile(m, panel, DAYS[:2])
    assert row["visible"] == row["positive"] == row["unavailable"] == 1
    assert row["positive_next"]["lower"] == 1
    assert all(s["affordable_positive"] == 0 for s in row["scenarios"].values())
    m.bars[S, first] = replace(m.bars[S, first], close=D("56.773"))
    row = _profile(m, panel, DAYS[:2])
    assert row["scenarios"]["commission"]["positive_affordable_next"]["inside"] == 1
    assert row["scenarios"]["base"]["affordable_positive"] == 0


def test_next_open_edges_nonpositive_trends_and_window_endpoint():
    m, panel = _sample()
    panel[DAYS[1]][S] = replace(panel[DAYS[1]][S], momentum=D(0))
    panel[DAYS[3]][S] = replace(panel[DAYS[3]][S], momentum=D("-0.0000000001"))
    m.bars[S, DAYS[1]] = replace(m.bars[S, DAYS[1]], open=D("1.1"))
    m.bars[S, DAYS[2]] = replace(m.bars[S, DAYS[2]], open=D("0.9"))
    row = _profile(m, panel)
    assert row["positive"] == 5 and row["visible"] == 7
    assert row["visible_next"]["lower"] == 1 and row["positive_next"]["lower"] == 0
    assert row["positive_next"]["upper"] == row["positive_next"]["end"] == 1
    assert row["positive_next"]["inside"] == 3
    for scenario in row["scenarios"].values():
        assert scenario["affordable_visible"] == 7 and scenario["affordable_positive"] == 5
        assert scenario["positive_affordable_next"] == row["positive_next"]
    m.bars[S, DAYS[1]] = replace(m.bars[S, DAYS[1]], open=D("1.101"))
    with pytest.raises(ValueError, match="invalid next"):
        _profile(m, panel)


def test_suspended_and_event_day_have_no_fallback_reference():
    m, panel = _sample()
    gap = S, DAYS[2]
    del m.bars[gap]
    del panel[DAYS[2]][S]
    m.suspended.add(gap)
    m.events[S, DAYS[4]] = _event(4, cash="0.01", paid=DAYS[5])
    row = _profile(m, panel)
    assert row["visible_next"]["suspended"] == row["visible_next"]["event"] == 1
    assert row["positive"] == 6
    with pytest.raises(ValueError, match="unexpected tradable"):
        checks._open(m, {gap: (D(1), D(0))}, S, DAYS[1], DAYS[2], ())
    with pytest.raises(ValueError, match="reference mismatch"):
        checks._open(m, {}, S, DAYS[0], DAYS[1], (D("1.1"), D("0.9")))


def test_no_reinvestment_fixed_initial_share_and_distinct_record_lot():
    m, _ = _sample()
    m.events[S, DAYS[2]] = _event(2, ratio="0.35806260")
    m.events[S, DAYS[3]] = _event(3, cash="0.02", paid=DAYS[4])
    m.events[S, DAYS[5]] = _event(5, cash="0.05", paid=DAYS[6])
    m.bars[S, DAYS[5]] = replace(m.bars[S, DAYS[5]], close=D(3))
    held = checks._holding(m, S, DAYS[1], DAYS[5])
    unit, lot = held["per_initial_unit"], held["per_initial_lot"]
    assert D(unit["final_units"]) == D("0.35806260") and D(lot["final_units"]) == 36
    assert D(unit["economic_return"]) == D("0.35806260")*D("3.07")-1
    assert D(lot["cash_paid"]) == D("0.72") and D(lot["cash_due"]) == D("1.80")
    assert D(lot["economic_return"]) == D("0.1052")
    assert len(held["events"]) == 3
    later = checks._holding(m, S, DAYS[1], DAYS[6])["per_initial_lot"]
    assert D(later["cash_paid"]) == D("2.52") and not D(later["cash_due"])


def test_initial_ex_close_does_not_get_a_second_distribution():
    m, _ = _sample()
    m.events[S, DAYS[1]] = _event(1, cash="0.1", paid=DAYS[3])
    m.events[S, DAYS[2]] = _event(2, ratio="2")
    m.events[S, DAYS[3]] = _event(3, cash="0.05", paid=DAYS[4])
    m.bars[S, DAYS[-1]] = replace(m.bars[S, DAYS[-1]], close=D("0.45"))
    held = checks._holding(m, S, DAYS[1], DAYS[-1])
    for name in ("per_initial_unit", "per_initial_lot"):
        assert D(held[name]["economic_return"]) == 0
    assert len(held["events"]) == 2


def test_missing_or_inconsistent_terms_block_economic_value():
    m, _ = _sample()
    for event, reason in (
        (_event(2, cash="0.2"), "cash"),
        (replace(_event(2, ratio="0.35806260"), rounding="exact"), "conversion"),
        (replace(_event(2, ratio="2"), record_date=DAYS[2]), "window"),
        (replace(_event(2, ratio="2"), kind="unknown"), "conversion"),
    ):
        m.events[S, DAYS[2]] = event
        with pytest.raises(ValueError, match=reason):
            checks._holding(m, S, DAYS[0], DAYS[-1])


def test_json_profiles_fixed_h1_clock_no_july_or_previous_income(monkeypatch):
    m, panel = _sample(sig.SYMBOLS)
    limits = sig._bands(m, sig.SYMBOLS)
    proof = dict(
        signals_sha256=checks.SIGNALS, version=sig.VERSION,
        price_limits=dict(bands_sha256=checks.BANDS, inferred=len(limits)),
        candidate_days=len(DAYS)*12,
    )
    monkeypatch.setattr(sig, "signals", lambda _: (panel, proof))
    monkeypatch.setattr(sig, "bands", lambda _: limits)
    full = checks.run(m)
    assert json.loads(json.dumps(full)) == full and not full["actual_account_returns"]
    assert full["windows_sha256"] == sig.digest(full["windows"])
    h1 = full["windows"]["2026H1"]
    assert h1["sessions"] == 4 and len(h1["funds"]) == 12
    row = h1["funds"][S]
    assert row["holding"]["start_close_date"] == "2025-12-31"
    assert row["visible"] == 4 and row["visible_next"]["end"] == 1
    m.bars[S, DAYS[-1]] = replace(m.bars[S, DAYS[-1]], open=D("1.10"), close=D("1.05"))
    changed = checks.run(m)
    assert h1 == changed["windows"]["2026H1"]
    assert full["windows"]["full"] != changed["windows"]["full"]
    proof["signals_sha256"] = "changed"
    with pytest.raises(ValueError, match="unreviewed"):
        checks.run(m)
