"""Publication can be retried on either side of COMMIT without duplicating a file."""

import json
import os
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest

from app.database import incremental_files as inc, lake_binding as lake, parquet_registry as reg
from app.repositories.warm_layer import WarmLayerStore
from scripts.maintenance import (
    export_warm_layer as export,
    incremental_catalog as catalog,
    warm_publication as writer,
)


@pytest.fixture
def enrolled(tmp_path, monkeypatch):
    with duckdb.connect() as c:
        if not c.execute("""SELECT installed FROM duckdb_extensions()
                              WHERE extension_name='ducklake'""").fetchone()[0]:
            pytest.skip("DuckLake extension not installed")
    data = tmp_path.resolve()
    monkeypatch.setattr(reg, "receipt", lambda path: {
        "layers": {}, "archives": {}, "releases": {}
    } if path.absolute() == data else None)
    return data


def _emit(data, tag, parent=None, value=12, *, empty=False):
    root = data / "warm/exported"
    with writer.draft(root, tag, parent) as release, duckdb.connect() as c:
        tables = []
        if not empty:
            c.execute("CREATE SCHEMA market")
            c.execute("""CREATE TABLE market.daily_bar AS
                SELECT 'A' symbol, DATE '2026-11-11' trade_date, 'none' adjust_type,
                    ?::DECIMAL(24,10) AS close""", [value])
            result = export.export_table(
                c, schema="market", table="daily_bar", date_column="trade_date",
                warm_root=root, release_tag=tag,
            )
            assert export.verify_export(c, result)
            doc = json.loads(result.manifest_path.read_bytes())
            tables.append({k: doc[k] for k in ("schema", "table", "row_count",
                                               "min_date", "max_date")})
        summary = dict(release_tag=tag, base_release_tag=parent, partial_release=bool(parent),
                       all_ok=True, tables=tables)
        writer.publish(release, summary)
    return release


def test_only_new_physical_files_get_snapshots(enrolled):
    data = enrolled
    first = _emit(data, "r1")
    second = _emit(data, "r2", "r1", 13)
    third = _emit(data, "r3", "r2")
    _emit(data, "r4", "r3", empty=True)
    assert next(first.rglob("*.parquet")).samefile(next(third.rglob("*.parquet")))
    assert not next(first.rglob("*.parquet")).samefile(next(second.rglob("*.parquet")))
    assert catalog.audit(data) == dict(releases=4, snapshots=2, files=2, rows=2)
    assert inc.index(data)["snapshots"] == ["r1", "r2"]
    store = WarmLayerStore(data / "warm")
    assert set(store.release_dependencies("r1")) == {"r1", "r2", "r3", "r4"}
    for tag, value in zip(("r1", "r2", "r3", "r4"), (12, 13, 12, 12), strict=True):
        with store.connect(attach_control=False, release_tag=tag) as c:
            assert c.execute("SELECT close FROM market.daily_bar").fetchall() == [(value,)]
    file = next(third.rglob("*.parquet"))
    body = file.read_bytes()
    file.unlink()
    file.write_bytes(body)
    with pytest.raises(ValueError, match="detached"):
        lake.layer_scan(third / "market/daily_bar")


def test_first_increment_can_alias_a_sealed_release_without_a_catalog(enrolled, monkeypatch):
    data = enrolled
    with monkeypatch.context() as m:
        m.setattr(reg, "receipt", lambda _: None)
        release = _emit(data, "p1")
    folder = release / "market/daily_bar"
    manifest = folder / "manifest.json"
    source = next(folder.rglob("*.parquet"))
    sha = writer.digest(release / inc.SUMMARY)
    historical = {
        "summary": sha, "manifest": [manifest.stat().st_size, writer.digest(manifest)],
        "files": {source.relative_to(folder).as_posix(): [source.stat().st_size,
                                                        writer.digest(source)]},
    }
    monkeypatch.setattr(reg, "receipt", lambda _: {
        "releases": {"p1": sha}, "layers": {"p1/market/daily_bar": historical},
        "archives": {}, "aliases": {},
    })
    file = next(_emit(data, "r2", "p1").rglob("*.parquet"))
    assert file.samefile(source)
    assert not (data / inc.ROOT / inc.CATALOG).exists()
    assert catalog.audit(data) == dict(releases=1, snapshots=0, files=0, rows=0)
    file.unlink()
    file.write_bytes(source.read_bytes())
    with pytest.raises(ValueError, match="detached"):
        catalog.audit(data)


def test_missing_index_cannot_hide_inherited_only_release(enrolled):
    _emit(enrolled, "r1", empty=True)
    (enrolled / inc.ROOT / inc.INDEX).unlink()
    for check in (catalog.audit, inc.retained):
        with pytest.raises(ValueError, match="untracked"):
            check(enrolled)
    (enrolled / inc.ROOT).rename(enrolled / "disconnected")
    with pytest.raises(ValueError, match="untracked"):
        catalog.audit(enrolled)


def test_catalog_audit_and_publish_are_exclusive_but_readers_work(enrolled, monkeypatch):
    from app.repositories import warm_verification
    from app.utils.duckdb_write_lock import DuckDbWriteLockTimeout

    root = enrolled / inc.ROOT
    assert not catalog.audit(enrolled)["releases"] and not root.exists()
    _emit(enrolled, "r1")
    with catalog.lease(root):
        with pytest.raises(DuckDbWriteLockTimeout):
            catalog.audit(enrolled)
        with pytest.raises(DuckDbWriteLockTimeout):
            _emit(enrolled, "r2", "r1", empty=True)
        store = WarmLayerStore(enrolled / "warm")
        assert not store.release_path("r2").exists() and not (root / inc.PENDING).exists()
        with store.connect(attach_control=False, release_tag="r1") as c:
            assert c.execute("SELECT close FROM market.daily_bar").fetchone() == (12,)
    _emit(enrolled, "r2", "r1", empty=True)
    _emit(enrolled, "r3", "r2", empty=True)
    calls = []
    check = warm_verification.checked_layer

    def counted(c, path, summary):
        calls.append(path)
        return check(c, path, summary)

    monkeypatch.setattr(warm_verification, "checked_layer", counted)
    assert catalog.audit(enrolled)["releases"] == 3 and len(calls) == 1
    assert catalog.audit(enrolled)["releases"] == 3 and len(calls) == 2


def test_multiset_checks_bound_date_ranges_and_keep_nulls(monkeypatch):
    monkeypatch.setattr(catalog, "_CHECK_ROWS", 2)
    with duckdb.connect() as c:
        c.execute("""CREATE TABLE actual AS SELECT * FROM (VALUES
            (NULL, 1), (DATE '2026-01-01', 2), (DATE '2026-01-01', 2),
            (DATE '2026-04-01', 3), (DATE '2026-04-01', 4)) t(trade_date, i)""")
        assert catalog.same_rows(c, "actual", "(SELECT * FROM actual ORDER BY i DESC)", 5)
        for query in (
            "SELECT * FROM actual WHERE i IS NOT NULL LIMIT 4",
            "SELECT trade_date,i::BIGINT AS i FROM actual",
            "SELECT trade_date,CASE WHEN i=1 THEN 4 ELSE i END AS i FROM actual",
            "SELECT trade_date,CASE WHEN i=4 THEN 3 ELSE i END AS i FROM actual",
            "SELECT trade_date,i FROM actual WHERE i!=2 UNION ALL "
            "SELECT DATE '2026-01-01',i::INT FROM range(2,4) t(i)",
        ):
            assert not catalog.same_rows(c, "actual", f"({query})", 5)


def test_resume_rechecks_parent_of_inherited_only_release(enrolled, monkeypatch):
    parent = _emit(enrolled, "r1")

    def interrupt(*args):
        raise RuntimeError("stop before registration")

    with monkeypatch.context() as m:
        m.setattr(catalog, "append", interrupt)
        with pytest.raises(RuntimeError, match="stop before"):
            _emit(enrolled, "r2", "r1", empty=True)
    file = next(parent.rglob("*.parquet"))
    file.write_bytes(b"x" * file.stat().st_size)
    with pytest.raises(ValueError, match="dependency"):
        writer.resume(enrolled, "r2")
    assert not (parent.parent / "r2" / inc.SUMMARY).exists()


@pytest.mark.parametrize("where", ["before", "committed", "indexed", "visible"])
def test_resume_one_publication_after_interruption(enrolled, monkeypatch, where):
    data = enrolled
    _emit(data, "r1")
    store = WarmLayerStore(data / "warm")
    release = store.release_path("r2")
    original = os.replace
    unlink = Path.unlink

    def interrupt(*_):
        raise RuntimeError("interruption")

    def replace(src, target):
        if where == "indexed" and target == release / inc.SUMMARY:
            interrupt()
        original(src, target)

    def finish(path, *a, **kw):
        if where == "visible" and path.name == inc.PENDING:
            interrupt()
        return unlink(path, *a, **kw)

    with monkeypatch.context() as m:
        if where == "before":
            m.setattr(catalog, "append", interrupt)
        if where == "committed":
            m.setattr(catalog, "_members", lambda *a, **kw: interrupt())
        m.setattr(os, "replace", replace)
        m.setattr(Path, "unlink", finish)
        with pytest.raises(RuntimeError, match="interruption"):
            _emit(data, "r2", "r1", 14)
    assert store.latest_release_tag == ("r2" if where == "visible" else "r1")
    if where != "visible":
        with pytest.raises((ValueError, FileNotFoundError)):
            store.table_globs("market", "daily_bar", "r2")
    assert store.table_globs("market", "daily_bar", "r1")
    with pytest.raises(ValueError, match="pending"):
        store.release_dependencies("r1")
    with pytest.raises(ValueError, match="pending"):
        _emit(data, "r3", "r1")
    with pytest.raises(ValueError, match="pending"):
        writer.resume(data, "r1")
    writer.resume(data, "r2")
    assert store.latest_release_tag == "r2"
    assert catalog.audit(data) == dict(releases=2, snapshots=2, files=2, rows=2)
    assert not (data / inc.ROOT / inc.PENDING).exists()


def test_tampering_does_not_fall_through_to_parent(enrolled):
    data = enrolled
    folder = _emit(data, "r1")
    store = WarmLayerStore(data / "warm")
    extra = folder / "raw/daily_bar"
    extra.mkdir(parents=True)
    (extra / "extra.parquet").touch()
    with pytest.raises(ValueError, match="unexpected"):
        store.table_globs("raw", "daily_bar", "r1")
    with pytest.raises(ValueError, match="unregistered"):
        catalog.audit(data)
    summary = folder / inc.SUMMARY
    summary.write_text('{"all_ok":true}')
    with pytest.raises(ValueError, match="dependency"):
        store.release_lineage("r1")


def test_control_default_increment_reuses_and_keeps_reversions(enrolled, monkeypatch):
    data = enrolled
    db = data / "control.duckdb"
    store = WarmLayerStore(data / "warm")
    _emit(data, "r0", empty=True)
    monkeypatch.setattr(export, "EXPORT_TABLES", [("market", "daily_bar", "trade_date")])
    with duckdb.connect(str(db)) as c:
        c.execute("""CREATE SCHEMA market;
            CREATE TABLE market.daily_bar AS SELECT symbol, DATE '2026-12-25' trade_date,
                'none' adjust_type, 11::DECIMAL(24,10) AS close, NULL::VARCHAR note
            FROM (VALUES ('A'),('B')) t(symbol)
        """)

    def publish(tag, *args):
        assert export.main(["--db-path", str(db), "--warm-root", str(data / "warm/exported"),
                            "--release-tag", tag, *args]) == 0
        return json.loads((store.release_path(tag) / inc.SUMMARY).read_bytes())

    assert publish("r1")["tables"][0]["row_count"] == 2
    assert publish("r2")["inherited_rows"] == {"market.daily_bar": 2}
    assert not list(store.release_path("r2").rglob("*.parquet"))
    for tag, price in (("r3", 12), ("r4", 11)):
        with duckdb.connect(str(db)) as c:
            c.execute("UPDATE market.daily_bar SET close=? WHERE symbol='A'", [price])
        doc = publish(tag)
        assert doc["tables"][0]["row_count"] == 1
        with store.connect(attach_control=False, release_tag=tag) as c:
            assert c.execute("SELECT close FROM market.daily_bar ORDER BY symbol").fetchall() == [
                (price,), (11,)
            ]
    assert publish("r5", "--standalone")["base_release_tag"] is None
    assert catalog.audit(data)["rows"] == 4
    _assert_codec(data)


def _assert_codec(data):
    paths = [str(p) for p in (data / "warm/exported").rglob("*.parquet")]
    with duckdb.connect() as c:
        assert c.execute("SELECT DISTINCT compression FROM parquet_metadata(?)",
                         [paths]).fetchall() == [("UNCOMPRESSED",)]


def test_retrying_unnumbered_factor_preserves_original_clocks(enrolled):
    from scripts.factors import backfill_warm_factors as factors

    data = enrolled
    _emit(data, "r0", empty=True)
    prices = data / "prices_qfq"
    prices.mkdir()
    with duckdb.connect() as c:
        c.execute("""COPY (SELECT 'A' symbol, 'stock' security_type,
            DATE '2026-01-01'+i::INTEGER trade_date, (10+i)::DECIMAL(24,10) AS close,
            990::DECIMAL(24,4) AS volume, 100::DECIMAL(24,4) AS amount FROM range(80) t(i))
            TO ? (FORMAT PARQUET, COMPRESSION UNCOMPRESSED)""", [str(prices / "prices.parquet")])
    store = WarmLayerStore(data / "warm")

    def run(tag, version):
        assert factors.main([
            "--warm-root", str(data / "warm"), "--curated-root", str(data),
            "--start-date", "2026-02-10", "--end-date", "2026-02-12",
            "--factors", "momentum_20", "--factor-version", version, "--release-tag", tag,
        ]) == 0
        return json.loads((store.release_path(tag) / inc.SUMMARY).read_bytes())

    assert run("r1", "v1")["tables"][0]["row_count"] == 3
    assert run("r2", "v1")["inherited_rows"] == {"factor.factor_value": 3}
    assert run("r3", "v2")["tables"][0]["row_count"] == 3
    assert catalog.audit(data) == dict(releases=4, snapshots=2, files=2, rows=6)
    rows = []
    for tag in ["r1", "r2", "r3"]:
        with store.connect(attach_control=False, release_tag=tag) as c:
            rows.append(c.execute("SELECT * FROM factor.factor_value ORDER BY ALL").fetchall())
    assert rows[0] == rows[1] and len(rows[2]) == 6
    _assert_codec(data)


def test_valuation_clocks_are_reused_without_erasing_revisions(enrolled):
    from scripts.ingest.eastmoney.collect_valuation_history import _publish_gated
    from scripts.maintenance.checkpoint_warm_layer import checkpoint
    from scripts.research.stock_reference_price import _shares
    from scripts.research.valuation_inventory import valuation_layers

    data = enrolled
    _emit(data, "r0", empty=True)
    store = WarmLayerStore(data / "warm")

    def observe(tag, stamp, price, **kwargs):
        summary = dict(release_tag=tag, base_release_tag=store.latest_release_tag,
                       all_ok=True, partial_release=True, tables=[], accepted_rows=2)
        query = f"""SELECT symbol, DATE '2026-01-01' trade_date,
            (CASE WHEN symbol='A' THEN {price} ELSE 9 END)::DECIMAL(18,4) AS close,
            100::DECIMAL(30,6) AS free_shares_a, 120::DECIMAL(30,6) AS total_shares,
            NULL::DECIMAL(30,6) AS float_market_cap,
            FALSE AS pit_verified, 'eastmoney' AS source_name, '{stamp}' AS observed_at
            FROM (VALUES ('A'),('B')) t(symbol)"""
        _publish_gated(store.warm_root, summary, query, **kwargs)
        return summary

    assert observe("dry", "t0", 9, dry_run=True)["dry_run"]
    assert not store.release_path("dry").exists()
    assert observe("r1", "t1", 10)["tables"][0]["row_count"] == 2
    assert observe("r2", "t1", 10)["inherited_rows"] == {"research.valuation_history": 2}
    for tag, stamp, price in (("r3", "t2", 10), ("r4", "t3", 11), ("r5", "t4", 11)):
        assert observe(tag, stamp, price)["tables"][0]["row_count"] == 2
        with store.connect(attach_control=False, release_tag=tag) as c:
            assert c.execute("""SELECT close,observed_at,pit_verified
                FROM research.valuation_history ORDER BY symbol""").fetchall() == [
                (price, stamp, False), (9, stamp, False)
            ]
    folder = store.release_path("r5") / "research/valuation_history"
    manifest = json.loads((folder / "manifest.json").read_bytes())
    assert manifest["frozen_members"]["donors"] == ["r1", "r4"]
    with duckdb.connect() as c:
        assert c.execute("""SELECT symbol,close,__valuation_owner
            FROM read_parquet(?) ORDER BY symbol""", [str(next(folder.rglob("*.parquet")))]
        ).fetchall() == [("A", None, "r4"), ("B", None, "r1")]
    checkpoint(store, "r5", "r6", publish=True)
    assert valuation_layers(store, "r6") == valuation_layers(store, "r5")
    day = date(2026, 1, 1)
    ref = SimpleNamespace(symbols=("A", "B"), days=(day,))
    with duckdb.connect() as c:
        shares = _shares(c, ref, valuation_layers(store, "r6"))
        quote = shares["A", day][1][0]
        assert (quote.close, quote.free, quote.total) == (11, 100, 120)
        assert (quote.observed, quote.source, quote.pit) == ("t4", "eastmoney", False)
    assert catalog.audit(data) == dict(releases=7, snapshots=4, files=4, rows=8)
    _assert_codec(data)


def test_daily_receipts_keep_clocks_and_exact_json(enrolled, monkeypatch):
    from app.database import incremental_members as members, market_history as history
    from app.repositories.market.status_lineage import _layer_inputs

    data = enrolled
    root = data / "warm/exported"
    _emit(data, "p1", empty=True)
    (data / history.ROOT).mkdir()
    (data / history.ROOT / "READY.json").touch()
    owner = data / "owner.parquet"
    monkeypatch.setattr(members, "basis", lambda data, name:
                        f"read_parquet({lake.sql_path(owner.as_posix())})")
    with writer.draft(root, "p2", "p1") as release, duckdb.connect() as c:
        c.execute("""CREATE SCHEMA raw;
            CREATE SCHEMA control_history;
            CREATE TABLE raw.daily_bar AS SELECT 7::BIGINT id, 10::BIGINT batch_id,
                DATE '2026-11-12' trade_date, 'A' symbol, 'x' source_name,
                12.1234::DECIMAL(18,4) AS close, '{"a": 1}'::JSON raw_payload, 'x' row_hash,
                TIMESTAMPTZ '2026-12-01 12:34:56+00' AS imported_at;
            CREATE TABLE control_history.raw_receipts AS SELECT 'raw.daily_bar' relation_name,
                i::BIGINT id, 7::BIGINT owner_id FROM range(11,13) t(i)
        """)
        c.execute("COPY raw.daily_bar TO ? (FORMAT PARQUET, COMPRESSION UNCOMPRESSED)",
                  [owner.as_posix()])
        c.execute("""UPDATE raw.daily_bar
            SET id=11,batch_id=13,imported_at=imported_at+INTERVAL 1 DAY;
            INSERT INTO raw.daily_bar SELECT * REPLACE (
                12 AS id, '{"a":1}'::JSON AS raw_payload
            ) FROM raw.daily_bar
        """)
        summary = dict(release_tag="p2", base_release_tag="p1", tables=[], all_ok=True)
        export.write_table(c, release, summary, "raw", "daily_bar", "trade_date")
        writer.publish(release, summary)
        path = next(release.rglob("*.parquet"))
        assert c.execute("""SELECT id,__frozen_body_id,raw_payload::VARCHAR
            FROM read_parquet(?) ORDER BY id""", [str(path)]).fetchall() == [
            (11, 7, None), (12, None, '{"a":1}')
        ]
        expected = c.execute("SELECT * FROM raw.daily_bar ORDER BY id").fetchall()
    physical, shared = _layer_inputs({str(path): "p2"})
    assert not physical and shared == {release / "raw/daily_bar": "p2"}
    with pytest.raises(ValueError, match="misidentified"):
        _layer_inputs({str(path): "p1"})
    store = WarmLayerStore(data / "warm")
    with store.connect(attach_control=False, release_tag="p2") as c:
        assert c.execute("SELECT * FROM raw.daily_bar ORDER BY id").fetchall() == expected
    assert catalog.audit(data)["rows"] == 2
    _assert_codec(data)


def test_only_known_generations_are_readable(enrolled):
    data = enrolled
    folder = _emit(data, "d1")
    store = WarmLayerStore(data / "warm")
    with store.connect(attach_control=False) as c:
        assert c.execute("SELECT count(*) FROM market.daily_bar").fetchone()[0] == 1
    file = next(folder.rglob("*.parquet"))
    file.write_bytes(b"0" * file.stat().st_size)
    with pytest.raises(ValueError, match="dependency"):
        store.connect(attach_control=False)
    with pytest.raises(ValueError, match="dependency"):
        catalog.audit(data)
    extra = store.release_path("d2")
    extra.mkdir()
    (extra / inc.SUMMARY).write_text('{"all_ok":true}')
    with pytest.raises(ValueError, match="unregistered"):
        store.release_lineage()
