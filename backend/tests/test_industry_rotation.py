"""Synthetic fixed ETF baskets exercise the close-only indicator and offline CLI."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D, Inexact, localcontext

import pytest

from scripts.ingest import industry_etf_contract as contract, industry_etf_market as market
from scripts.ingest.industry_etf_evidence import Receipt
from scripts.research import industry_etf_signals as etf, industry_rotation as rrg

A, B, C = contract.SYMBOLS[:3]


def _market(n=319):
    days = tuple(date(2023, 1, 3) + timedelta(days=i*2) for i in range(n))
    listings = dict.fromkeys(contract.SYMBOLS, days[0])
    bars = {
        (symbol, d): market.Bar(symbol, d, D(1), D(1), D(1), D(1), D(100), D(100))
        for symbol in listings for d in days
    }
    now = datetime(2026, 12, 27, tzinfo=UTC)
    receipts = tuple(
        Receipt(s, "synthetic", i, i, "test", now, now)
        for i, s in enumerate(listings, 1)
    )
    return market.Market(days, listings, bars, {}, frozenset(), "", "", receipts)


def _pin(monkeypatch, m):
    # Pin the synthetic contract instead of bypassing any calendar or version check.
    monkeypatch.setattr(contract, "START", m.days[0])
    monkeypatch.setattr(contract, "END", m.days[-1])
    monkeypatch.setattr(contract, "SESSIONS", len(m.days))
    monkeypatch.setattr(contract, "CALENDAR", contract.digest(list(map(str, m.days))))
    sources = contract.digest(sorted([r.symbol, r.source, r.sha256] for r in m.receipts))
    monkeypatch.setattr(contract, "SOURCE_HASH", sources)
    monkeypatch.setattr(etf, "SOURCE_HASH", sources)
    sha = contract.digest({
        "version": market.VERSION, "days": list(map(str, m.days)),
        "listings": {s: str(d) for s, d in m.listings.items()},
        "bars": market._strings(m.bars.values()), "events": market._strings(m.events.values()),
        "suspended": [[s, str(d)] for s, d in sorted(m.suspended)],
    })
    monkeypatch.setattr(etf, "MARKET_SHA256", sha)
    return replace(m, sha256=sha, evidence_sha256=contract.digest(market._strings(m.receipts)))


def _price(m, symbol, start, value):
    price = D(value)
    for day in m.days[start:]:
        key = symbol, day
        m.bars[key] = replace(
            m.bars[key], open=price, high=price, low=price, close=price, amount=price*100,
        )


def _event(m, symbol, index, kind, ratio="1", cash="0", *, prior=1):
    ex = m.days[index]
    m.events[symbol, ex] = contract.Event(
        symbol, m.days[0], m.days[index-prior], ex, None, D(cash), D(ratio),
        kind, "", "result", "plan",
    )


def test_exact_two_stage_lags_first_observation_and_axis_boundaries(monkeypatch):
    m = _market()
    _price(m, A, 1, "1.1")
    _price(m, B, 1, "0.9")
    m = _pin(monkeypatch, m)
    early = rrg.snapshot(m, m.days[-2])
    assert early["status"] == "blocked" and early["coordinates"] == []
    assert early["reason"] == "insufficient_history"
    assert early["window"]["earlier_sessions_required"] == early["window"]["shortfall"] == 1
    assert early["window"]["start"] is None
    assert early["window"]["available_from"] == str(m.days[0])
    report = rrg.snapshot(m, m.days[-1])
    assert report["status"] == "ok" and report["required_closes"] == 319
    assert report["window"]["consecutive_closes"] == 319 and not report["window"]["gaps"]
    assert report["window"]["calendar_sha256"] == contract.CALENDAR
    a, b = report["coordinates"][:2]
    # A jump on day 1 changes only the first of the 80 smoothed ratios.
    for row, first in ((a, D("100.5")), (b, D("99.5"))):
        expected = (19*100 + 10000/first) / 20
        assert row["rs_ratio"] == "100.0000000000"
        assert D(row["rs_momentum"]) == expected.quantize(D("1e-10"))
        assert row["quadrant"] == "neutral"


def test_common_rallies_and_declines_leave_both_axes_neutral(monkeypatch):
    m = _market()
    for symbol in contract.SYMBOLS:
        _price(m, symbol, 60, "1.17")
        _price(m, symbol, 290, "0.94")
    report = rrg.snapshot(_pin(monkeypatch, m), m.days[-1])
    assert len(report["coordinates"]) == len(contract.SYMBOLS)
    for point in report["coordinates"]:
        assert D(point["rs_ratio"]) == D(point["rs_momentum"]) == 100
        assert point["quadrant"] == "neutral"


def test_daily_equal_weight_basket_and_all_four_quadrants(monkeypatch):
    m = _market()
    # Equal and opposite daily moves leave the benchmark flat. The arithmetic
    # average of price levels would have drifted on the second day.
    _price(m, A, -2, "1.1")
    _price(m, B, -2, "0.9")
    _price(m, A, -1, "1.21")
    _price(m, B, -1, "0.81")
    m = _pin(monkeypatch, m)
    report = rrg.snapshot(m, m.days[-1])
    a, b, c = report["coordinates"][:3]
    assert (a["rs_ratio"], a["rs_momentum"]) == ("101.5500000000", "100.1025000000")
    assert (b["rs_ratio"], b["rs_momentum"]) == ("98.5500000000", "99.9025000000")
    assert [row["quadrant"] for row in (a, b, c)] == ["leading", "lagging", "neutral"]
    _price(m, A, 120, "1.1")
    _price(m, B, 120, "0.9")
    _price(m, A, -1, "1.045")
    _price(m, B, -1, "0.945")
    a, b = rrg.snapshot(_pin(monkeypatch, m), m.days[-1])["coordinates"][:2]
    assert (a["quadrant"], b["quadrant"]) == ("weakening", "improving")


def test_unilateral_move_affects_all_twelve_and_ignores_caller_precision(monkeypatch):
    m = _market()
    _price(m, A, -1, "1.1")
    m = _pin(monkeypatch, m)
    with localcontext(prec=3) as ctx:
        ctx.traps[Inexact] = True
        report = rrg.snapshot(m, m.days[-1])
    assert report == rrg.snapshot(m, m.days[-1])
    assert [r["symbol"] for r in report["coordinates"]] == list(contract.SYMBOLS)
    assert len(report["coordinates"]) == 12
    for row in report["coordinates"]:
        # Benchmark growth is 121/120. The final relative move enters each MA once.
        move = D(132 if row["symbol"] == A else 120)/121 - 1
        assert D(row["rs_ratio"]) == (100+5*move).quantize(D("1e-10"))
        assert D(row["rs_momentum"]) == (100+move/4).quantize(D("1e-10"))
    assert report["research_only"] and report["ex_post"]
    assert not any(report[k] for k in (
        "pit_verified", "tradability_verified", "survivorship_bias_resolved", "automatic_promotion",
    ))
    assert report["market_sha256"] == m.sha256 and report["evidence_sha256"] == m.evidence_sha256
    assert json.loads(json.dumps(report, allow_nan=False)) == report


def test_cash_split_merge_cancel_price_changes_once_on_ex_date(monkeypatch):
    m = _market()
    _event(m, A, 165, "split", ratio="2")
    _price(m, A, 165, "0.5")
    _event(m, B, 220, "merge", ratio="0.5")
    _price(m, B, 220, "2")
    _event(m, C, 318, "cash_dividend", cash="0.1")
    _price(m, C, 318, "0.9")
    result = rrg.snapshot(_pin(monkeypatch, m), m.days[-1])
    assert result["status"] == "ok"
    for row in result["coordinates"]:
        assert row["rs_ratio"] == row["rs_momentum"] == "100.0000000000"
        assert row["quadrant"] == "neutral"
    key = C, m.days[-1]
    m.events[key] = replace(m.events[key], announced_date=m.days[-1])
    with pytest.raises(ValueError, match="chronology"):
        rrg.snapshot(_pin(monkeypatch, m), m.days[-1])


def test_future_and_expired_observations_cannot_change_coordinates(monkeypatch):
    m = _market(323)
    when = m.days[320]
    base = rrg.snapshot(_pin(monkeypatch, m), when)
    assert base["window"]["start"] == str(m.days[2])
    _price(m, A, 0, "1.02")
    _price(m, A, 2, "1")
    _price(m, B, 321, "0.7")
    _event(m, B, 321, "cash_dividend", cash="0.1")
    updated = rrg.snapshot(_pin(monkeypatch, m), when)
    assert updated["market_sha256"] != base["market_sha256"]
    assert updated["coordinates_sha256"] == base["coordinates_sha256"]
    assert updated["coordinates"] == base["coordinates"]


def test_one_suspension_or_missing_close_interrupts_every_symbol(monkeypatch):
    m = _market(321)
    key = A, m.days[1]
    m = replace(m, suspended=frozenset([key]))
    with pytest.raises(ValueError, match="ambiguous"):
        rrg.snapshot(_pin(monkeypatch, m), m.days[-2])
    del m.bars[key]
    _event(m, A, 2, "split", ratio="2", prior=2)
    _price(m, A, 2, "0.5")
    m = _pin(monkeypatch, m)
    report = rrg.snapshot(m, m.days[-2])
    assert report["reason"] == "interrupted_basket" and report["coordinates"] == []
    assert report["window"]["shortfall"] == 1
    assert report["window"]["gaps"] == [
        dict(trade_date=str(m.days[1]), suspended=[A], missing=[]),
    ]
    resumed = rrg.snapshot(m, m.days[-1])
    assert resumed["status"] == "ok" and len(resumed["coordinates"]) == 12
    assert all(v["quadrant"] == "neutral" for v in resumed["coordinates"])
    del m.bars[B, m.days[-3]]
    bad = rrg.snapshot(_pin(monkeypatch, m), m.days[-1])
    assert bad["status"] == "blocked" and not bad["coordinates"]
    assert bad["window"]["gaps"][0]["missing"] == [B]
    assert bad["window"]["consecutive_closes"] == 2


def test_no_rolling_to_previous_day_or_accepting_tampered_inputs(monkeypatch):
    m = _pin(monkeypatch, _market())
    day = m.days[-1]
    assert rrg.snapshot(m, day-timedelta(days=1))["reason"] == "not_a_session"
    assert rrg.snapshot(m, day+timedelta(days=1))["reason"] == "outside_frozen_calendar"
    with pytest.raises(ValueError, match="trading date"):
        rrg.snapshot(m, datetime(2023, 1, 3))
    with pytest.raises(ValueError, match="calendar"):
        rrg.snapshot(replace(m, days=m.days[::-1]), day)
    with pytest.raises(ValueError, match="calendar"):
        rrg.snapshot(replace(m, days=m.days[:1]+m.days[2:]), day)
    with pytest.raises(ValueError, match="receipt"):
        rrg.snapshot(replace(m, evidence_sha256="unknown"), day)
    with pytest.raises(ValueError, match="market"):
        rrg.snapshot(replace(m, research_only=False), day)
    with pytest.raises(ValueError, match="market"):
        rrg.snapshot(replace(m, pit_verified=True), day)
    _price(m, A, -1, "1.001")
    with pytest.raises(ValueError, match="changed"):
        rrg.snapshot(m, day)
    _price(m, A, -1, "0")
    with pytest.raises(ValueError, match="invalid ETF close"):
        rrg.snapshot(_pin(monkeypatch, m), day)


def test_cli_reads_once_emits_single_date_and_blocks_without_archive(monkeypatch, capsys):
    m = _pin(monkeypatch, _market())
    args = ["--as-of", str(m.days[-1])]
    calls = []

    def load():
        calls.append(1)
        return m

    monkeypatch.setattr(market, "load_market", load)
    assert rrg.main(args) == 0
    ok = json.loads(capsys.readouterr().out)
    assert ok["as_of"] == str(m.days[-1]) and len(ok["coordinates"]) == 12
    assert rrg.main(["--as-of", "2099-01-01"]) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "outside_frozen_calendar"
    with pytest.raises(SystemExit):
        rrg.main(["--as-of", "20230103"])
    assert calls == [1]

    def missing():
        raise ValueError("incomplete or oversized industry ETF scope")

    monkeypatch.setattr(market, "load_market", missing)
    assert rrg.main(args) == 1
    blocked = json.loads(capsys.readouterr().out)
    assert blocked["status"] == "blocked" and not blocked["coordinates"]
    assert blocked["reason"] == "archive_missing_or_wrong_scope"
    assert blocked["retry_command"].endswith("--as-of " + args[1])
    assert blocked["archive"]["end"] == args[1] and blocked["required_closes"] == 319
