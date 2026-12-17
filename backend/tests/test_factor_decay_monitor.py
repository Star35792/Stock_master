import json
import sys
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import duckdb
import pytest

from app.repositories.research_monitoring import Profile, settings
from app.services.factor_decay import assess, factor_decay_report
from scripts.factors import factor_decay_monitor as cli

DAYS = [date(2025, 1, 1) + timedelta(days=i) for i in range(181)]


def profiles(values):
    return [
        Profile(day, Decimal(v), "v1", "research_only")
        for day, v in zip(DAYS[: len(values)], values, strict=True)
    ]


def test_negative_preset_does_not_treat_a_low_raw_hit_rate_as_failure():
    rows = profiles(["-.2", "-.1"] * 90)
    item = assess("momentum_20", "v2-qfq-2y", rows, DAYS)
    assert item["status"] == "stable"
    assert item["rolling_60"]["positive_rate"] == 0
    assert item["rolling_60"]["aligned_rate"] == 1
    assert item["rolling_120"]["ir"] == -3
    assert len(item["recent"]) == 20
    assert assess("unknown", "v", rows, DAYS)["reasons"] == ["unknown_direction"]
    assert assess("unknown", "v", rows, DAYS, -1)["status"] == "stable"


@pytest.mark.parametrize(
    "tail, status, reasons",
    [
        ([".3", ".1"] * 30, "stable", []),
        ([".3", ".01"] * 30, "decaying", ["ir_drop_over_50pct"]),
        (["-.1", "-.2"] * 30, "failed", ["mean_sign_flip", "aligned_rate_below_45pct"]),
    ],
)
def test_60_day_alerts(tail, status, reasons):
    rows = profiles([".29", ".31"] * 60 + tail)
    item = assess("volume_stability_20", "v", rows, DAYS)
    assert item["status"] == status
    assert item["reasons"] == reasons


def test_gaps_constant_values_and_mixed_versions_are_not_silently_filled():
    rows = profiles([".25", ".1"] * 90)
    for invalid in (
        rows[:119],
        rows[:-2] + rows[-1:],
        rows[:-1] + [replace(rows[-1], rank_ic=None)],
        rows[:-1] + [replace(rows[-1], code_version="other")],
        profiles([".1"] * 180),
        rows + [rows[0]],
    ):
        item = assess("volume_stability_20", "v", invalid, DAYS)
        assert item["status"] == "insufficient_evidence"
        assert item["reasons"]
    gap = assess("volume_stability_20", "v", rows[:-2] + rows[-1:], DAYS)
    assert gap["recent"][-2]["rank_ic_1d"] is None
    assert gap["rolling_60"]["count"] == 59
    assert gap["rolling_60"]["mean"] is None


def test_closed_session_cutoff_and_read_only_cli(tmp_path, monkeypatch, capsys):
    path = tmp_path / "fixture.duckdb"
    with duckdb.connect(str(path)) as db:
        db.execute("""
            CREATE SCHEMA market;
            CREATE SCHEMA factor;
            CREATE TABLE market.trading_calendar AS
                SELECT 'SH' AS exchange, d::date AS trade_date, isodow(d) <= 5 AS is_open
                FROM generate_series(DATE '2025-01-01', DATE '2025-10-01', INTERVAL 1 DAY) t(d);
            CREATE TABLE factor.factor_profile AS
                SELECT 'volume_stability_20' AS factor_name, 'v2' AS factor_version,
                    trade_date, ((day(trade_date)%2+1)*0.1)::DECIMAL(12,8) AS rank_ic_1d,
                    CASE WHEN trade_date >= '2025-09-05' THEN 'later' ELSE 'v' END code_version,
                    'research_only' AS evidence_eligibility
                FROM market.trading_calendar WHERE is_open AND trade_date <= '2025-09-05'
        """)
    monkeypatch.setattr(settings, "metadata_db_path", str(path))
    stamp = path.stat().st_mtime_ns
    item = factor_decay_report(date(2025, 9, 5))["factors"][0]
    assert item == factor_decay_report(date(2025, 9, 7))["factors"][0]
    assert item["profile_date"] == date(2025, 9, 4)
    assert item["code_versions"] == ["v"]
    assert item["status"] == "stable"
    assert factor_decay_report(date(2025, 1, 1))["factors"] == []
    assert factor_decay_report(date(2025, 9, 5), "missing")["reason"] == "no_matching_profiles"
    assert factor_decay_report(date(2025, 9, 10))["factors"][0]["lag_sessions"] == 2
    args = ["cli", "--as-of", "2025-09-07", "--factor-name", "volume_stability_20"]
    monkeypatch.setattr(sys, "argv", args)
    cli.main()
    first = capsys.readouterr().out
    cli.main()
    assert first == capsys.readouterr().out
    assert json.loads(first)["factors"][0]["rolling_120"]["count"] == 120
    monkeypatch.setattr(sys, "argv", [*args, "--format", "markdown"])
    cli.main()
    assert "volume_stability_20@v2" in capsys.readouterr().out
    assert path.stat().st_mtime_ns == stamp
