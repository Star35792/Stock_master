import json

import duckdb

from scripts.maintenance import export_warm_layer, warm_publication


def _source_db(path) -> None:
    con = duckdb.connect(str(path))
    try:
        con.execute("CREATE SCHEMA market")
        con.execute("CREATE TABLE market.daily_bar (symbol VARCHAR, trade_date DATE)")
        con.execute("INSERT INTO market.daily_bar VALUES ('000001.SZ', '2026-11-11')")
    finally:
        con.close()


def test_failed_export_reclaims_its_unpublished_release(tmp_path, monkeypatch) -> None:
    source = tmp_path / "source.duckdb"
    warm_root = tmp_path / "warm" / "exported"
    _source_db(source)
    monkeypatch.setattr(
        export_warm_layer,
        "EXPORT_TABLES",
        [("market", "daily_bar", "trade_date"), ("missing", "table", "trade_date")],
    )

    result = export_warm_layer.main(
        ["--db-path", str(source), "--warm-root", str(warm_root), "--release-tag", "failed"]
    )

    assert result == 1
    assert not (warm_root / "failed").exists()


def test_failed_row_count_verification_reclaims_release(tmp_path, monkeypatch) -> None:
    source = tmp_path / "source.duckdb"
    warm_root = tmp_path / "warm" / "exported"
    _source_db(source)
    monkeypatch.setattr(export_warm_layer, "EXPORT_TABLES", [
        ("market", "daily_bar", "trade_date"), ("missing", "table", "trade_date")
    ])
    original_export = export_warm_layer.export_table
    attempted = []

    def record_export(*args, **kwargs):
        attempted.append((kwargs["schema"], kwargs["table"]))
        return original_export(*args, **kwargs)

    monkeypatch.setattr(export_warm_layer, "export_table", record_export)
    monkeypatch.setattr(export_warm_layer, "verify_export", lambda *_: False)

    assert export_warm_layer.main(
        ["--db-path", str(source), "--warm-root", str(warm_root), "--release-tag", "bad-count"]
    ) == 1
    assert attempted == [("market", "daily_bar")]
    assert not (warm_root / "bad-count").exists()


def test_cleanup_failure_never_marks_release_as_valid(tmp_path, monkeypatch) -> None:
    source = tmp_path / "source.duckdb"
    warm_root = tmp_path / "warm" / "exported"
    _source_db(source)
    monkeypatch.setattr(export_warm_layer, "EXPORT_TABLES", [
        ("market", "daily_bar", "trade_date"), ("missing", "table", "trade_date")
    ])
    monkeypatch.setattr(
        warm_publication.shutil, "rmtree", lambda *_: (_ for _ in ()).throw(OSError("denied"))
    )

    assert export_warm_layer.main(
        ["--db-path", str(source), "--warm-root", str(warm_root), "--release-tag", "orphan"]
    ) == 1
    assert (warm_root / "orphan").exists()
    assert not (warm_root / "orphan" / "export_summary.json").exists()


def test_existing_release_is_not_overwritten_or_removed(tmp_path, monkeypatch) -> None:
    source = tmp_path / "source.duckdb"
    warm_root = tmp_path / "warm" / "exported"
    _source_db(source)
    monkeypatch.setattr(
        export_warm_layer, "EXPORT_TABLES", [("market", "daily_bar", "trade_date")]
    )
    args = ["--db-path", str(source), "--warm-root", str(warm_root), "--release-tag", "done"]

    assert export_warm_layer.main(args) == 0
    summary = warm_root / "done" / "export_summary.json"
    before = summary.read_bytes()
    assert json.loads(before)["all_ok"] is True

    assert export_warm_layer.main(args) == 1
    assert summary.read_bytes() == before


def test_only_identical_published_partitions_share_bytes(tmp_path, monkeypatch):
    source = tmp_path / "source.duckdb"
    root = tmp_path / "warm" / "exported"
    _source_db(source)
    monkeypatch.setattr(export_warm_layer, "EXPORT_TABLES", [("market", "daily_bar", "trade_date")])

    def publish(tag):
        assert export_warm_layer.main([
            "--db-path", str(source), "--warm-root", str(root), "--release-tag", tag,
        ]) == 0
        return next((root / tag).rglob("*.parquet"))

    first = publish("first")
    second = publish("identical")
    assert first.samefile(second)
    with duckdb.connect(str(source)) as c:
        c.execute("UPDATE market.daily_bar SET symbol='000002.SZ'")
    changed = publish("corrected")
    assert not changed.samefile(first)
    assert first.read_bytes() == second.read_bytes()


def test_delta_inherits_exact_rows_but_allows_return_to_earlier_value(tmp_path, monkeypatch):
    from app.repositories.warm_layer import WarmLayerStore

    source = tmp_path / "source.duckdb"
    root = tmp_path / "warm" / "exported"
    with duckdb.connect(str(source)) as c:
        c.execute("""
            CREATE SCHEMA market;
            CREATE TABLE market.daily_bar AS SELECT symbol, DATE '2026-11-11' trade_date,
                'none' adjust_type, 10.00::DECIMAL(18,4) AS close, NULL::VARCHAR AS note
            FROM (VALUES ('A'),('B')) t(symbol)
        """)
    monkeypatch.setattr(export_warm_layer, "EXPORT_TABLES", [("market", "daily_bar", "trade_date")])

    def publish(tag, parent=None):
        args = ["--db-path", str(source), "--warm-root", str(root), "--release-tag", tag]
        if parent:
            args += ["--base-release-tag", parent]
        assert export_warm_layer.main(args) == 0
        return json.loads((root / tag / "export_summary.json").read_bytes())

    publish("r1")
    assert publish("r2", "r1")["inherited_rows"] == {"market.daily_bar": 2}
    assert not list((root / "r2").rglob("*.parquet"))
    for i, price in ((3, 11), (4, 10)):
        with duckdb.connect(str(source)) as c:
            c.execute("UPDATE market.daily_bar SET close=? WHERE symbol='A'", [price])
        meta = publish(f"r{i}", f"r{i-1}")
        assert meta["tables"][0]["row_count"] == 1
        assert meta["inherited_rows"] == {"market.daily_bar": 1}
        store = WarmLayerStore(warm_root=root.parent)
        with store.connect(attach_control=False, release_tag=f"r{i}") as c:
            assert c.execute("SELECT close FROM market.daily_bar ORDER BY symbol").fetchall() == [
                (price,), (10,)
            ]
