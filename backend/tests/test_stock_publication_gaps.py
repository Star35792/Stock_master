"""Check availability only. Fixtures use DuckDB memory tables, never a control reader."""

import json
from contextlib import nullcontext
from datetime import date, timedelta
from types import SimpleNamespace

import duckdb
import pytest

from scripts.research import stock_publication_gaps as gaps
from tests import test_stock_reference_price as source

db, warm = source.db, source.warm
DAY, NAMES = source.DAY, [source.SYMBOL]
FIRST, MIDDLE, LAST = source.DAYS[-3:]
OTHER = "600000.SH"


@pytest.fixture
def published(warm, monkeypatch):
    db, other_calls = warm
    connections = []

    def memory(path, *, config):
        assert path == ":memory:" and config["max_temp_directory_size"] == "0B"
        connections.append(path)
        return nullcontext(db)

    monkeypatch.setattr(gaps, "duckdb", SimpleNamespace(connect=memory, Error=duckdb.Error))
    monkeypatch.setattr(gaps.market, "reference", lambda *args: pytest.fail("control reference"))
    yield db, connections
    assert not other_calls


def inspect(start=FIRST, end=LAST, names=NAMES):
    return gaps.read(start, end, names, "delta")


def test_release_only_commands_never_open_main_or_return_a_factor(published, capsys):
    db, calls = published
    db.execute("DROP SCHEMA market CASCADE")
    args = ["--start-date", str(FIRST), "--as-of", str(LAST),
            "--symbol", NAMES[0], "--release-tag", "delta"]
    assert gaps.main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert calls == [":memory:"]
    assert result["research_only"] and result["diagnostic_only"]
    for field in ("pit_verified", "calendar_verified", "control_database_opened",
                  "corporate_actions_verified", "security_lifetime_verified",
                  "execution_eligible", "tradability_verified", "factor_values_computed",
                  "collection_executed"):
        assert result[field] is False
    assert result["status"] == "ok" and result["valuation_issue"] is None
    row, = result["results"]
    assert row["checked_dates"] == list(map(str, (FIRST, MIDDLE, LAST)))
    assert row["observed_after_own_settlement_dates"] == list(map(str, (FIRST, MIDDLE)))
    assert "reference_cny" not in row and "turnover_proxy" not in row
    assert row["native_gaps"] == row["valuation_gaps"] == {}


def test_only_matching_dates_compare_missing_native_share_conflicts_and_late_records(published):
    db, _ = published
    db.execute("UPDATE bars SET turnover_rate=NULL WHERE trade_date=?", [FIRST])
    db.execute("UPDATE bars SET turnover_rate=101 WHERE trade_date=?", [MIDDLE])
    db.execute("DELETE FROM valuation WHERE trade_date=?", [FIRST])
    db.execute("""INSERT INTO valuation SELECT * REPLACE ('newer' AS layer, 11 AS close)
                  FROM valuation WHERE trade_date=?""", [MIDDLE])
    db.execute("INSERT INTO valuation SELECT * FROM valuation WHERE trade_date=?", [LAST])
    row, = inspect()["results"]
    assert row["status"] == "partial" and row["published_bar_count"] == 3
    assert row["native_gaps"] == {"missing_turnover_pct": [FIRST], "invalid_turnover_pct": [MIDDLE]}
    assert row["valuation_gaps"] == {
        "missing_valuation": [FIRST], "valuation_close_mismatch": [MIDDLE],
        "duplicate_valuation": [LAST],
    }
    before = row["inputs_sha256"]
    db.execute("UPDATE valuation SET observed_at='malformed' WHERE trade_date>?", [DAY])
    assert inspect()["results"][0] == row
    db.execute("UPDATE valuation SET observed_at='malformed' WHERE trade_date=?", [LAST])
    assert inspect()["results"][0]["inputs_sha256"] != before


def test_absent_or_bad_valuation_chain_leaves_native_gaps_known(published, monkeypatch):
    db, _ = published
    db.execute("ALTER TABLE bars DROP COLUMN turnover_rate")

    def invalid(*args):
        raise ValueError("private path")

    for reader, reason in ((invalid, "invalid_valuation_inventory"),
                           (lambda *args: [], "valuation_unpublished")):
        monkeypatch.setattr(gaps.market, "valuation_layers", reader)
        report = inspect()
        assert report["status"] == "partial" and report["valuation_issue"] == reason
        row, = report["results"]
        assert row["native_gaps"] == {"missing_turnover_pct": [FIRST, MIDDLE, LAST]}
        assert row["valuation_gaps"] is row["valuation_without_bar_dates"] is None
        assert row["observed_after_own_settlement_dates"] is None


def test_cross_stock_absence_and_valuation_only_rows_never_imply_a_session(published):
    db, _ = published
    db.execute("DELETE FROM bars WHERE trade_date=?", [MIDDLE])
    db.execute("""INSERT INTO bars SELECT * REPLACE ('600000.SH' AS symbol,
                  ? AS trade_date, 9999 AS selected_raw_id) FROM bars WHERE trade_date=?""",
               [MIDDLE, LAST])
    first, other = inspect(names=[OTHER, *NAMES])["results"]
    assert first["valuation_without_bar_dates"] == first["absent_on_peer_dates"] == [MIDDLE]
    assert first["valuation_gaps"] == {} and first["checked_dates"] == [FIRST, LAST]
    assert other["absent_on_peer_dates"] == [FIRST, LAST]
    assert other["valuation_gaps"] == {"missing_valuation": [MIDDLE]}
    db.execute("DELETE FROM bars WHERE trade_date BETWEEN ? AND ?", [FIRST, LAST])
    empty = inspect()
    assert empty["status"] == "blocked" and empty["reason"] == "no_checkable_bar"
    assert empty["results"][0]["valuation_without_bar_dates"] == [FIRST, MIDDLE, LAST]
    assert not empty["results"][0]["valuation_gaps"]


def test_only_checkable_peer_rows_can_indicate_an_absence(published):
    db, _ = published
    weekend = LAST + timedelta(days=1)
    db.execute("DELETE FROM bars WHERE trade_date IN (?, ?)", [FIRST, MIDDLE])
    db.execute("DELETE FROM valuation WHERE trade_date IN (?, ?)", [FIRST, MIDDLE])
    for i, day in enumerate((FIRST, MIDDLE, weekend)):
        db.execute("""INSERT INTO bars SELECT * REPLACE ('600000.SH' AS symbol,
                      ? AS trade_date, ? AS selected_raw_id, ? AS is_suspect, ? AS security_type)
                      FROM bars WHERE symbol=? AND trade_date=?""",
                   [day, 9000+i, day == MIDDLE, "etf" if day == FIRST else "stock", *NAMES, LAST])
    first, other = inspect(end=weekend, names=[*NAMES, OTHER])["results"]
    assert first["status"] == "ok" and not first["absent_on_peer_dates"]
    assert other["absent_on_peer_dates"] == [LAST]
    assert other["excluded_bars"] == {
        "weekend_bar": [weekend], "wrong_security_type": [FIRST], "untrusted_bar": [MIDDLE],
    }


def test_bad_rows_and_duplicate_ids_are_separate_from_missing_inputs(published):
    db, _ = published
    week = source.DAYS[-6:]
    db.execute("UPDATE bars SET selected_raw_id=9000 WHERE trade_date IN (?,?)", week[:2])
    db.execute("UPDATE bars SET selected_raw_id=NULL WHERE trade_date=?", [week[2]])
    db.execute("UPDATE bars SET is_suspect=true WHERE trade_date=?", [FIRST])
    db.execute("UPDATE bars SET amount=1 WHERE trade_date=?", [MIDDLE])
    db.execute("INSERT INTO bars SELECT * FROM bars WHERE trade_date=?", [LAST])
    weekend = week[0] + timedelta(days=1)
    assert weekend.weekday() == 5
    db.execute("""INSERT INTO bars SELECT * REPLACE (? AS trade_date, 9999 AS selected_raw_id)
                  FROM bars WHERE trade_date=?""", [weekend, FIRST])
    db.execute("DELETE FROM valuation")
    row, = inspect(start=week[0])["results"]
    assert row["excluded_bars"] == {
        "invalid_or_reused_raw_id": week[:2], "weekend_bar": [weekend],
        "untrusted_bar": [FIRST], "infeasible_trades": [MIDDLE], "duplicate_bar": [LAST],
    }
    assert row["missing_raw_id_dates"] == row["checked_dates"] == [week[2]]
    assert row["valuation_gaps"] == {"missing_valuation": [week[2]]}


def test_range_and_explicit_release_checked_before_opening_files(monkeypatch):
    monkeypatch.setattr(gaps.candles, "WarmLayerStore", lambda: pytest.fail("unexpected scan"))
    for args in ((LAST, FIRST, NAMES, "delta"),
                 (LAST - timedelta(days=gaps.MAX_DAYS), LAST, NAMES, "delta"),
                 (DAY, DAY, NAMES, ""), (date.max, date.max, NAMES, "delta"),
                 (DAY, DAY, NAMES*2, "delta")):
        with pytest.raises(ValueError):
            gaps.read(*args)


def test_invalid_daily_inventory_never_becomes_an_empty_coverage_claim(monkeypatch, capsys):
    def damaged(*args):
        raise ValueError("private inventory path")

    monkeypatch.setattr(gaps.candles, "checked_release", damaged)
    assert gaps.main(["--start-date", str(FIRST), "--as-of", str(LAST), "--symbol", NAMES[0],
                      "--release-tag", "delta"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "blocked" and not result["results"]
    assert result["reason"] == "invalid_daily_bar_inventory"
