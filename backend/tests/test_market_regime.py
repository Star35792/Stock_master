import json
import sys
from collections import deque
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import duckdb
import pytest

from app.repositories.research_monitoring import MarketDay, market_days, read_market, settings
from app.services import market_regime
from app.services.market_regime import HISTORY, classify_days
from scripts.research import market_regime as cli

START = date(2023, 1, 1)


def synthetic(i):
    return MarketDay(
        START + timedelta(days=i),
        100,
        Decimal(1000 + i % 11),
        Decimal(1000 + i % 17),
        0,
        100,
        0,
        2 * (i % 21 + 1) ** 2,
        10 + i % 15,
        25,
        90,
        35 + i % 11,
        i % 7,
        1,
        80,
        40 + i % 10,
    )


def test_no_future_sessions_and_strict_full_windows():
    days = [synthetic(i) for i in range(HISTORY + 6)]
    rows = classify_days(days)
    assert all(d["status"] == "warmup" and d["regime"] is None for d in rows[:HISTORY])
    assert rows[HISTORY]["status"] == "ok"
    assert rows[HISTORY] == classify_days(days[: HISTORY + 1])[-1]
    assert classify_days(days, days[-2].trade_date) == rows[-2:]
    assert all(0 < metric["percentile"] <= 1 for metric in rows[-1]["indicators"].values())
    assert rows[-1]["indicators"]["above_ma60"]["value"] == Decimal(43) / 80
    days[60] = replace(days[60], amount=None)
    assert classify_days(days)[HISTORY]["status"] == "insufficient_evidence"
    days = [replace(day, samples60=100, above60=20) for day in days]
    row = classify_days(days)[-1]
    assert row["indicators"]["above_ma60"]["reason"] == "zero_variance"
    assert row["regime"] is None


def test_sql_universe_and_nonconsecutive_observations():
    with duckdb.connect(":memory:") as db:
        db.execute("""
            CREATE SCHEMA market;
            CREATE TABLE market.trading_calendar AS
                SELECT 'SH' AS exchange, DATE '2023-01-01' + i::INT AS trade_date, true AS is_open
                FROM range(63) t(i);
            CREATE TABLE market.daily_bar AS
                SELECT trade_date, symbol, 'none' AS adjust_type, 'stock' AS security_type,
                       'trusted' AS quality_status, false AS is_suspect, false AS is_suspended,
                       100::DECIMAL amount, 22::DECIMAL volume, NULL::DECIMAL turnover_rate,
                       (CASE WHEN symbol='B' THEN 200-dayofyear(trade_date)
                             ELSE dayofyear(trade_date) END)::DECIMAL(18,4) AS close
                FROM market.trading_calendar
                CROSS JOIN unnest(['A','B','C','D','E','F','G']) t(symbol)
                WHERE dayofyear(trade_date) <> 62;
            UPDATE market.daily_bar SET security_type='index' WHERE symbol='C';
            UPDATE market.daily_bar SET adjust_type='qfq' WHERE symbol='D';
            UPDATE market.daily_bar SET is_suspect=true WHERE symbol='E';
            UPDATE market.daily_bar SET quality_status='rejected' WHERE symbol='F';
            UPDATE market.daily_bar SET is_suspended=true WHERE symbol='G'
                OR (symbol='A' AND dayofyear(trade_date)=45);
        """)
        days = market_days(db, None, date(2023, 3, 4), HISTORY)
        assert len(days) == 63
        assert days[0].stocks == 2 and days[0].returns == 0
        assert days[1].return_sum == 100000000 - 100000000 // 199
        assert days[1].up == days[1].down == 1
        assert days[18].samples20 == 0
        assert days[19].samples20 == 2 and days[19].above20 == 1
        assert days[19].highs == days[19].lows == 1
        assert days[45].returns == 1
        assert days[59].samples60 == 1 and days[59].above60 == 0
        assert days[61].stocks == 0 and days[61].amount is None
        assert days[62].returns == days[62].samples20 == 0
        subset = market_days(db, days[60].trade_date, days[61].trade_date, 20)
        assert len(subset) == 22 and subset[0].trade_date == days[40].trade_date
        assert subset[-2].samples20 == days[60].samples20


def test_repeating_decimal_constant_is_not_a_signal():
    stats = market_regime._standardize(deque([Decimal(1) / 3] * 250))
    assert stats["reason"] == "zero_variance" and stats["z"] is None


@pytest.mark.parametrize(
    ("missing", "reason"),
    [(True, "missing warm release parent: parent"), (False, "Incomplete warm lineage: parent")],
)
def test_unusable_warm_ancestor_blocks_release(tmp_path, monkeypatch, missing, reason):
    monkeypatch.setattr(settings, "warm_layer_root", str(tmp_path))
    for name in ["child"] if missing else ["child", "parent"]:
        root = tmp_path / "exported" / name
        root.mkdir(parents=True)
        meta = {"all_ok": name == "child"}
        if name == "child":
            meta["base_release_tag"] = "parent"
        (root / "export_summary.json").write_text(json.dumps(meta), encoding="utf-8")
    with pytest.raises(ValueError, match=reason):
        read_market(None, START, HISTORY, "child")


def test_cli_does_not_forward_fill_latest_session(monkeypatch, capsys):
    days = [synthetic(i) for i in range(HISTORY + 2)]
    days[-1] = replace(days[-1], stocks=0, amount=None, volume=None)

    def fake_read(start, end, history, release):
        assert history == HISTORY and release == "fixture"
        return release, days

    monkeypatch.setattr(market_regime, "read_market", fake_read)
    args = [
        "cli",
        "--start-date",
        str(days[-2].trade_date),
        "--end-date",
        str(days[-1].trade_date),
        "--release-tag",
        "fixture",
    ]
    monkeypatch.setattr(sys, "argv", args)
    cli.main()
    report = json.loads(capsys.readouterr().out)
    assert len(report["series"]) == 2
    assert report["last_classified_date"] == str(days[-2].trade_date)
    assert report["latest"]["status"] == "missing_market_data"
    assert report["latest"]["regime"] is None
    monkeypatch.setattr(sys, "argv", [*args, "--format", "table"])
    cli.main()
    assert "missing_market_data" in capsys.readouterr().out
    with pytest.raises(ValueError):
        market_regime.market_regime_report(days[-1].trade_date, START)
