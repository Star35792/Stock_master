"""Regression tests for the opt-in DuckLake migration and replay controls."""

from decimal import Decimal as D

import duckdb
import pytest

from scripts.research import lake_market, migrate_research_lake as migration


def test_content_checks_include_duplicates_types_and_revisions():
    with duckdb.connect() as c:
        q = "SELECT 2.5000::DECIMAL(18,4) AS close"
        migration.identical(c, q, q)
        for bad in (
            q + " UNION ALL " + q,
            q.replace("2.5000", "2.5001"),
            q.replace("18,4", "18,3"),
        ):
            with pytest.raises(ValueError):
                migration.identical(c, q, bad)
        with pytest.raises(ValueError, match="null logical key"):
            migration.stats(c, "SELECT NULL AS symbol, NULL AS list_date", "market.security")
        assert not lake_market.install(c, "another-tag")


def test_delta_winner_masks_bad_price_before_quality_filtering():
    with duckdb.connect() as c:
        c.execute("""
            ATTACH ':memory:' AS ctrl;
            CREATE SCHEMA market;
            CREATE SCHEMA ctrl.market;
            CREATE TABLE market.daily_bar AS
            SELECT '600000.SH' AS symbol, DATE '2024-02-21' AS trade_date,
                   'none' AS adjust_type,'suspect' AS quality_status,true AS is_suspect;
            CREATE TABLE ctrl.market.daily_bar AS
            SELECT * REPLACE('trusted' AS quality_status,false AS is_suspect) FROM market.daily_bar;
            INSERT INTO ctrl.market.daily_bar SELECT * REPLACE('600001.SH' AS symbol)
            FROM ctrl.market.daily_bar
        """)
        blocks = migration.project(c, "market.daily_bar", "true")
        assert c.execute(blocks["market.daily_bar"]).fetchall() == []
        assert c.execute(blocks["tail.daily_bar"]).fetchone()[0] == "600001.SH"
        c.execute("INSERT INTO market.daily_bar FROM market.daily_bar")
        with pytest.raises(ValueError, match="duplicate pinned"):
            migration.project(c, "market.daily_bar", "true")


def test_partitions_cover_once_and_only_key_time():
    with duckdb.connect() as c:
        for name in migration.LARGE:
            terms = [f"({p})::INT" for _, p in migration.split(name)]
            sql = (
                "SELECT min(n),max(n) FROM (SELECT "
                + "+".join(terms)
                + """ AS n FROM
                (SELECT unnest(generate_series(DATE '1980-01-01',DATE '2030-01-01',
                    INTERVAL 1 DAY))::DATE AS trade_date))"""
            )
            assert c.execute(sql).fetchone() == (1, 1)
    assert all(
        "report_date" not in cond for _, cond in migration.split("fundamental.financial_statement")
    )


def test_lake_transaction_restart_and_read_only_when_installed(tmp_path):
    with duckdb.connect() as c:
        if not c.execute(
            "SELECT installed FROM duckdb_extensions() WHERE extension_name='ducklake'"
        ).fetchone()[0]:
            pytest.skip("integration requires the local signed DuckLake extension")
        migration.attach(c, tmp_path)
        c.execute("CREATE TABLE lake.marks AS SELECT 1.0000::DECIMAL(18,4) AS px")
        with pytest.raises(ValueError, match="abort"), migration.transaction(c):
            c.execute("INSERT INTO lake.marks VALUES (3.9999)")
            raise ValueError("abort")
        snap = c.execute("FROM lake.current_snapshot()").fetchone()[0]
    with duckdb.connect() as c:
        migration.attach(c, tmp_path, snapshot=snap)
        assert c.execute("FROM lake.marks").fetchall() == [(D("1.0000"),)]
        with pytest.raises(duckdb.Error, match="read-only"):
            c.execute("INSERT INTO lake.marks VALUES (4)")


def test_reject_changed_snapshot_and_ledger_after_restart(tmp_path, monkeypatch):
    """Give the staging code a single, synthetic six-row #89–94 control source."""
    from copy import deepcopy

    monkeypatch.setattr(migration.src, "KEYS", {"strategy.backtest_run": "id"})
    monkeypatch.setattr(migration.src, "guards", lambda: None)
    with duckdb.connect() as c:
        if not c.execute(
            "SELECT installed FROM duckdb_extensions() WHERE extension_name='ducklake'"
        ).fetchone()[0]:
            pytest.skip("integration requires the local signed DuckLake extension")
        c.execute("""
            ATTACH ':memory:' AS hist;
            CREATE SCHEMA hist.strategy;
            CREATE TABLE hist.strategy.backtest_run AS
                SELECT i AS id, '{}'::JSON AS parameters, 'success' AS status,
                    'synthetic' AS data_version FROM range(89,95) AS t(i)
        """)
        assert migration.migrate(c, tmp_path, limit=1) is None
        version = c.execute("FROM lake.current_snapshot()").fetchone()[0]
    with duckdb.connect() as c:
        assert migration.migrate(c, tmp_path) == version
        assert c.execute("SELECT count(*) FROM lake.strategy.backtest_run").fetchone() == (6,)
    with duckdb.connect() as c:
        tables = migration.verify(c, tmp_path, version)
        ready = dict(snapshot=version, tables=tables)
        migration.check_generation(c, tmp_path, ready)
        damaged = deepcopy(ready)
        damaged["tables"]["strategy.backtest_run"]["rows"] = 7
        with pytest.raises(ValueError, match="table receipts"):
            migration.check_generation(c, tmp_path, damaged)
    with duckdb.connect() as c:
        migration.attach(c, tmp_path, snapshot=version - 1)
        with pytest.raises(ValueError, match="wrong catalog snapshot"):
            migration.check_generation(c, tmp_path, dict(ready, snapshot=version - 1))


def test_context_reset_on_error_or_bad_release(monkeypatch):
    from contextlib import nullcontext

    monkeypatch.setattr(lake_market, "verify_ready", lambda: {"source": "digest", "snapshot": 10})
    monkeypatch.setattr(lake_market.src, "source", lambda: nullcontext(None))
    monkeypatch.setattr(lake_market.src, "inventory", lambda c: {})
    monkeypatch.setattr(lake_market.src, "checkpoint_hash", lambda info: "digest")
    with pytest.raises(ValueError, match="wrong warm release"), lake_market.snapshot():
        lake_market.install(None, "different")
    assert not lake_market.install(None, "different")
    with pytest.raises(ValueError, match="nested"), lake_market.snapshot(), lake_market.snapshot():
        pass
    assert not lake_market.install(None, "different")


def test_paths_serialization_detects_actual_divergence_not_container(tmp_path, monkeypatch):
    import gzip
    import json

    from scripts.research import lake_replay_audit as a

    monkeypatch.setattr(a, "FOLDER", tmp_path)
    control = dict(paths=[[[12, "unmodified"]]], proof={"old": "old"}, result={"panel": "test"})
    a.archive("20261229-1234", "source", control)
    path = next(tmp_path.glob("*.json.gz"))
    baseline = json.loads(gzip.decompress(path.read_bytes()))
    assert a.check(baseline, control) == 12
    control["paths"][0][0][1] = "altered"
    with pytest.raises(ValueError, match="period 0, account 0"):
        a.check(baseline, control)
