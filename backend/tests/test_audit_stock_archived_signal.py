import json
from datetime import timedelta
from hashlib import sha256
from types import SimpleNamespace

import duckdb
import pytest

from scripts.research.audit_stock_archived_signal import (
    CUTOFF,
    SIGNAL,
    _mount_prices,
    _verify_price_partitions,
)


def test_archive_mapped_months_preserve_original_cutoff_and_signature(tmp_path, monkeypatch):
    from scripts.research import audit_stock_archived_signal as archive

    paths = {}
    mapped = {}
    for schema in ("market", "raw"):
        folder = tmp_path / "retained" / schema / "daily_bar"
        paths[schema] = folder
        entries = []
        mapped[folder] = {}
        for month in (10, 11):
            file = folder / f"trade_year=2026/trade_month={month}/data_0.parquet"
            file.parent.mkdir(parents=True)
            file.write_bytes(bytes([month]))
            digest = sha256(bytes([month])).hexdigest()
            entries.append(dict(path=str(file.relative_to(tmp_path)), size=1, sha256=digest))
            mapped[folder][file.relative_to(folder).as_posix()] = [1, digest]
        manifest = dict(schema=schema, table="daily_bar", release_tag="retained", files=entries,
                        exported_at=(CUTOFF - timedelta(seconds=1)).isoformat())
        (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    store = SimpleNamespace(
        table_globs=lambda schema, *_: [paths[schema]], _release_is_complete=lambda _: True
    )
    _, original = _verify_price_partitions(store, "retained", (SIGNAL,), CUTOFF)
    for folder in paths.values():
        for key in mapped[folder]:
            (folder / key).unlink()
    monkeypatch.setattr(archive, "logical_files", mapped.get)
    monkeypatch.setattr(archive.lake_binding, "layer_scan", lambda folder: "sealed")
    groups, signature = _verify_price_partitions(store, "retained", (SIGNAL,), CUTOFF)
    assert signature == original
    with duckdb.connect() as db:
        db.execute("""
            CREATE TABLE sealed AS
            SELECT id, '600519.SH' symbol, dt trade_date, 'none' adjust_type,
                   'stock' security_type FROM (VALUES (1, DATE '2026-10-30'),
                   (2, DATE '2026-11-10'), (3, DATE '2026-11-11')) t(id, dt)
        """)
        _mount_prices(db, groups)
        for schema in paths:
            assert db.sql(f"SELECT id FROM {schema}.daily_bar ORDER BY 1").fetchall() == [
                (2,), (3,),
            ]
    mapped[paths["raw"]]["trade_year=2026/trade_month=11/data_0.parquet"][1] = "0" * 64
    with pytest.raises(ValueError, match="checksum mismatch"):
        _verify_price_partitions(store, "retained", (SIGNAL,), CUTOFF)


def test_archive_manifest_requires_in_scope_bytes_and_strict_export_cutoff(tmp_path):
    tag = "retained"
    dirs = {}
    files = {}
    for schema in ("market", "raw"):
        root = tmp_path / tag / schema / "daily_bar"
        file = root / "trade_year=2026" / "trade_month=11" / "data_0.parquet"
        file.parent.mkdir(parents=True)
        file.write_bytes(b"old")
        dirs[schema] = root
        files[schema] = file

    def manifest(schema, stamp):
        file = files[schema]
        body = {
            "schema": schema, "table": "daily_bar", "release_tag": tag,
            "exported_at": stamp.isoformat(),
            "files": [{
                "path": str(file.relative_to(tmp_path)),
                "size": 3, "sha256": sha256(b"old").hexdigest(),
            }],
        }
        (dirs[schema] / "manifest.json").write_text(json.dumps(body), encoding="utf-8")

    store = SimpleNamespace(
        table_globs=lambda schema, *_: [dirs[schema]],
        _release_is_complete=lambda _: True,
    )
    earlier = CUTOFF - timedelta(microseconds=1)
    manifest("market", earlier)
    manifest("raw", earlier)
    partitions, digest = _verify_price_partitions(store, tag, (SIGNAL,), CUTOFF)
    assert partitions == {schema: [[str(file)]] for schema, file in files.items()}
    assert len(digest) == 64

    files["raw"].write_bytes(b"new")
    with pytest.raises(ValueError, match="checksum mismatch"):
        _verify_price_partitions(store, tag, (SIGNAL,), CUTOFF)
    files["raw"].write_bytes(b"old")
    manifest("raw", CUTOFF)
    with pytest.raises(ValueError, match="export clock mismatch"):
        _verify_price_partitions(store, tag, (SIGNAL,), CUTOFF)
    manifest("raw", earlier)
    files["raw"].with_name("extra.parquet").write_bytes(b"bad")
    with pytest.raises(ValueError, match="coverage differs"):
        _verify_price_partitions(store, tag, (SIGNAL,), CUTOFF)


def test_archive_precedence_and_raw_business_keys(tmp_path):
    newest, older, conflicting = (tmp_path / f"{name}.parquet"
                                  for name in ("newest", "older", "conflicting"))
    with duckdb.connect(":memory:") as db:
        for path, rows in (
            (newest, "(1, 10), (NULL, 8), (NULL, 9)"),
            (older, "(1, 15), (2, 20)"),
            (conflicting, "(1, 10), (1, 11)"),
        ):
            db.execute(f"COPY (SELECT * FROM (VALUES {rows}) t(id, close)) TO ?", [str(path)])
        _mount_prices(db, {"raw": [[str(newest)], [str(older)]]})
        assert db.execute("SELECT id, close FROM raw.daily_bar ORDER BY id").fetchall() == [
            (1, 10), (2, 20),
        ]
    with duckdb.connect(":memory:") as db:
        with pytest.raises(ValueError, match="ambiguous business key"):
            _mount_prices(db, {"raw": [[str(conflicting)]]})
