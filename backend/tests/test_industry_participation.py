"""Synthetic receipts and pinned ETF windows. No external reads or saved prices."""

import json
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Context, Decimal as D, Inexact, localcontext
from fractions import Fraction as F

import pytest

from scripts.ingest import industry_etf_contract as contract, industry_etf_market as market
from scripts.research import industry_participation as study, industry_rotation as rotation
from tests.test_industry_rotation import A, B, C, _event, _market, _pin, _price

SYMBOLS = contract.SYMBOLS
FOURTH = SYMBOLS[3]


def _report(monkeypatch, m, index=-1):
    return study.snapshot(_pin(monkeypatch, m), m.days[index])


def test_mean_participation_and_strict_previous_twenty_day_high(monkeypatch):
    m = _market(60)
    _price(m, A, -1, "1.10")
    _price(m, B, -1, "0.90")
    _price(m, C, 0, "1.40")
    _price(m, C, -20, "1")
    _price(m, C, -1, "1.10")
    _price(m, FOURTH, -21, "1.10")
    _price(m, FOURTH, -20, "1")
    _price(m, FOURTH, -1, "1.10")
    report = _report(monkeypatch, m)
    assert report["status"] == "ok" and report["denominator"] == 12
    assert report["above_mean_20"] == dict(
        members=[A, C, FOURTH], count=3, denominator=12, proportion="0.25",
        ties=list(SYMBOLS[4:]), tie_count=8,
    )
    assert report["above_mean_60"]["members"] == [A, FOURTH]
    high = report["above_previous_high_20"]
    assert high["members"] == [A] and high["ties"] == list(SYMBOLS[3:])
    assert high["count"] == 1 and high["tie_count"] == 9
    with localcontext(Context(prec=36)):
        assert D(high["proportion"]) == D(1)/12
    assert report["windows"]["21"]["start"] == str(m.days[-21])
    assert report["windows"]["20"]["start"] == str(m.days[-20])
    assert report["windows"]["60"]["calendar_sha256"] == contract.CALENDAR


def test_repeating_chain_is_an_exact_tie_even_under_inexact_trap(monkeypatch):
    m = _market(60)
    # Symmetric excursions cancel exactly, including the first of the 20 closes.
    _price(m, A, -20, "1.05")
    _price(m, A, -19, "1")
    _price(m, A, -2, "0.95")
    _price(m, A, -1, "1")
    m = _pin(monkeypatch, m)
    with localcontext(prec=4) as ctx:
        ctx.traps[Inexact] = True
        report = study.snapshot(m, m.days[-1])
        assert ctx.traps[Inexact]
    assert report == study.snapshot(m, m.days[-1])
    assert report["above_mean_20"]["ties"] == list(SYMBOLS)
    assert report["above_mean_60"]["ties"] == list(SYMBOLS)
    assert A not in report["above_previous_high_20"]["ties"]


def test_split_merge_and_cash_do_not_create_spurious_participation(monkeypatch):
    m = _market(60)
    flat = _report(monkeypatch, m)
    _event(m, A, 40, "split", ratio="2")
    _price(m, A, 40, "0.5")
    _event(m, B, 44, "merge", ratio="0.5")
    _price(m, B, 44, "2")
    _event(m, C, 59, "cash_dividend", cash="0.10")
    _price(m, C, 59, "0.90")
    report = _report(monkeypatch, m)
    assert report["market_sha256"] != flat["market_sha256"]
    assert report["diagnostics_sha256"] == flat["diagnostics_sha256"]
    for name in ("above_mean_20", "above_mean_60", "above_previous_high_20"):
        assert report[name]["count"] == 0 and report[name]["ties"] == list(SYMBOLS)
    for row in report["salience_20"]["members"]:
        assert row["population_covariance"] == "0" and row["distinct_saliences"] == 1
    key = C, m.days[-1]
    m.events[key] = replace(m.events[key], announced_date=m.days[-1])
    with pytest.raises(ValueError, match="chronology"):
        _report(monkeypatch, m)


def test_salience_ranks_each_fund_over_time_against_same_day_simple_mean(monkeypatch):
    m = _market(21)
    # Six funds rise by 10% on day 1. A and B subsequently move in opposite pairs.
    for s in SYMBOLS[:6]:
        _price(m, s, 0, "10")
        _price(m, s, 1, "11")
    _price(m, A, 2, "11.33")
    _price(m, B, 2, "10.67")
    _price(m, A, 3, "10.197")
    _price(m, B, 3, "11.737")
    report = _report(monkeypatch, m)
    assert report["status"] == "partial" and report["above_mean_60"] is None
    result = report["salience_20"]
    assert result["benchmark_sha256"] == contract.digest(["1/20"] + ["0"] * 19)
    assert [r["symbol"] for r in result["members"]] == list(SYMBOLS)
    # A has sigmas 1/5, 3/13, 1/2 then 17 zeros. Day 2 outranks day 1 even
    # though its absolute deviation from the basket is smaller.
    a = result["members"][0]
    assert a["distinct_saliences"] == 4 and a["mean_return"] == "0.0015"
    ranks = [F(7, 10)**i for i in range(1, 21)]
    weighted = (ranks[2]/10 + 3*ranks[1]/100 - ranks[0]/10) / sum(ranks)
    with localcontext(Context(prec=36)):
        assert D(a["weighted_mean_return"]) == D(weighted.numerator)/weighted.denominator
        covariance = weighted - F(3, 2000)
        assert D(a["population_covariance"]) == D(covariance.numerator)/covariance.denominator
    assert result["members"][-1]["population_covariance"] == "0"


def test_ties_share_the_sum_of_occupied_weights_and_tiny_differences_survive():
    q = F(1, 3)
    scores = (q, q + F(1, 10**60), q, F(1, 7)) + (F(0),) * 16
    w = study._weights(scores)
    ranks = [F(7, 10)**i for i in range(1, 21)]
    assert sum(w) == 20 and w[0] == w[2] < w[1]
    assert w[0] == 10 * (ranks[1] + ranks[2]) / sum(ranks)
    assert w[3] == 20 * ranks[3] / sum(ranks)
    assert len(set(w[4:])) == 1 and w[4] == 20 * sum(ranks[4:]) / (16 * sum(ranks))
    assert study._weights(scores[::-1]) == w[::-1]
    assert study._weights((q,) * 20) == (F(1),) * 20
    with pytest.raises(ValueError, match="twenty"):
        study._weights(scores[:-1])


def test_opposite_changes_with_tied_salience_have_zero_covariance(monkeypatch):
    m = _market(21)
    _price(m, A, 1, "1.1")
    _price(m, B, 1, "0.9")
    for symbol in (A, B):
        _price(m, symbol, 20, "0.99")
    a, b, c, *_ = _report(monkeypatch, m)["salience_20"]["members"]
    assert a["distinct_saliences"] == b["distinct_saliences"] == 2
    assert a["weights_sha256"] == b["weights_sha256"] != c["weights_sha256"]
    assert a["population_covariance"] == b["population_covariance"] == "0"


@pytest.mark.parametrize("position,ready", [
    (-60, {20, 21}), (-22, {20, 21}), (-21, {20}), (-20, set()), (-1, set()),
])
@pytest.mark.parametrize("suspended", [True, False])
def test_one_omitted_close_blocks_whole_cross_section_only_where_required(
    monkeypatch, position, ready, suspended,
):
    m = _market(61)
    day = m.days[position]
    del m.bars[B, day]
    if suspended:
        m = replace(m, suspended=frozenset([(B, day)]))
    report = _report(monkeypatch, m)
    assert report["status"] == ("partial" if ready else "blocked")
    for n, names in study.WINDOWS.items():
        window = report["windows"][str(n)]
        if n in ready:
            assert not window["gaps"] and all(report[k] for k in names)
        else:
            assert window["reason"] == "interrupted_basket"
            assert all(report[k] is None for k in names)
            assert window["shortfall"] == n + position + 1
            assert window["gaps"] == [dict(
                trade_date=str(day), missing=[] if suspended else [B],
                suspended=[B] if suspended else [],
            )]


def test_restarted_window_does_not_apply_an_action_across_a_suspension(monkeypatch):
    m = _market(61)
    key = A, m.days[-21]
    m = replace(m, suspended=frozenset([key]))
    with pytest.raises(ValueError, match="ambiguous"):
        _report(monkeypatch, m)
    del m.bars[key]
    _event(m, A, -20, "split", ratio="2", prior=2)
    _price(m, A, -20, "0.5")
    report = _report(monkeypatch, m)
    assert report["above_mean_20"]["ties"] == list(SYMBOLS)
    assert report["salience_20"] is report["above_previous_high_20"] is None


def test_prefix_only_evidence_and_frozen_source_identity(monkeypatch):
    m = _market(65)
    before = _report(monkeypatch, m, 62)
    _price(m, A, 1, "1.05")
    _price(m, A, 3, "1")
    _event(m, B, 63, "split", ratio="2")
    _price(m, B, 63, "0.55")
    after = _report(monkeypatch, m, 62)
    assert before["market_sha256"] != after["market_sha256"]
    assert before["diagnostics_sha256"] == after["diagnostics_sha256"]
    assert before["windows"] == after["windows"]
    assert after["windows"]["60"]["start"] == str(m.days[3])
    m = _pin(monkeypatch, m)
    assert study.snapshot(m, m.days[0]+timedelta(days=1))["reason"] == "not_a_session"
    with pytest.raises(ValueError, match="trading date"):
        study.snapshot(m, datetime(2023, 1, 3))
    for bad in (
        replace(m, days=m.days[1:]), replace(m, evidence_sha256="changed"),
        replace(m, pit_verified=True), replace(m, research_only=False),
    ):
        with pytest.raises(ValueError):
            study.snapshot(bad, m.days[-1])
    _price(m, A, -1, "0.92")
    with pytest.raises(ValueError, match="changed"):
        study.snapshot(m, m.days[-1])


def test_archive_cli_scopes_and_shortfalls(monkeypatch, capsys):
    m = _pin(monkeypatch, _market(60))
    calls = []
    monkeypatch.setattr(market, "load_market", lambda: calls.append(1) or m)
    for i, status in ((18, "blocked"), (19, "partial"), (20, "partial"), (59, "ok")):
        assert study.main(["--as-of", str(m.days[i])]) == int(status == "blocked")
        report = json.loads(capsys.readouterr().out)
        assert report["status"] == status and report["version"] == study.VERSION
        assert report["windows"]["60"]["earlier_sessions_required"] == 59-i
        assert report["research_only"] and report["diagnostic_only"] and report["ex_post"]
        assert not any(report[k] for k in (
            "execution_eligible", "pit_verified", "tradability_verified",
            "survivorship_bias_resolved", "automatic_promotion",
        ))
        assert report["archive"]["source_sha256"] == contract.SOURCE_HASH
        assert report["evidence_sha256"] == m.evidence_sha256 and report["sources"] == ["synthetic"]
        assert report["retry_command"].endswith(f"industry_participation --as-of {m.days[i]}")
        assert report["salience_definition"]["weight_sum"] == 20
        assert report["salience_definition"]["covariance_ddof"] == 0
        assert report["salience_definition"]["delta"] == "0.7"
        assert report["salience_definition"]["offset"] == "0.1"
    assert study.main(["--as-of", "2099-01-01"]) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "outside_frozen_calendar"
    with pytest.raises(SystemExit):
        study.main(["--as-of", "20230103"])
    assert calls == [1] * 4

    def unavailable():
        raise ValueError("incomplete or oversized industry ETF scope")

    monkeypatch.setattr(market, "load_market", unavailable)
    assert study.main(["--as-of", str(m.days[0])]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["reason"] == "archive_missing_or_wrong_scope" and not report["windows"]


@pytest.mark.parametrize("module", [study, rotation])
def test_bad_archive_timestamp_is_redacted_for_both_commands(monkeypatch, capsys, module):
    def invalid_archive():
        raise OverflowError("private archive details")

    monkeypatch.setattr(market, "load_market", invalid_archive)
    assert module.main(["--as-of", str(contract.END)]) == 1
    captured = capsys.readouterr()
    assert not captured.err and "private archive details" not in captured.out
    report = json.loads(captured.out)
    assert report["status"] == "blocked" and report["reason"] == "unverified_market_inputs"
    assert report["version"] == module.VERSION


def test_original_rotation_complete_short_and_interrupted_reports_are_unchanged(monkeypatch):
    # Frozen before the shared CLI, scope and window extraction.
    m = _market()
    _price(m, A, 1, "1.1")
    _price(m, B, 1, "0.9")
    m = _pin(monkeypatch, m)
    full = rotation.snapshot(m, m.days[-1])
    short = rotation.snapshot(m, m.days[-2])
    del m.bars[C, m.days[-20]]
    interrupted = rotation.snapshot(_pin(monkeypatch, m), m.days[-1])
    assert list(map(contract.digest, (full, short, interrupted))) == [
        "675a6de947107bc01d53801ef60cdb2caaa2a8d4fe6f9814a87c9a3fde53cd2c",
        "617686bd5b3576f35c0e451a699d8ee9353236917d55bf1828eeccc40494863a",
        "3183a85de906263626b26aea6508f0f6ed0f8e0f58a6c059a8de94101c9bc066",
    ]
