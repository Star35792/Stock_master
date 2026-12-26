"""Contract tests for the replay's warm-release consumption chain (P0-2).

Before this change ``replay_dynamic_stock_pool.py`` pinned one parent directory,
verified only its 2022-2024 partitions, and built ``market.daily_bar`` directly
from those files. A new delta / checkpoint release was therefore invisible to
the replay. These tests build real temporary Parquet releases (the same pattern
as ``test_warm_layer_release_resolution.py``) to prove that the whole parent
chain is consumed and that parent history is not rewritten.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path

import duckdb
import pytest

from app.repositories.warm_layer import WarmLayerStore
from scripts.research import replay_dynamic_stock_pool as replay

_FIRST = date(2022, 5, 5)
_SECOND = date(2022, 5, 6)


def _row(symbol: str, day: date, close: float) -> tuple:
    return (symbol, day, "none", close, close, 1000.0, close * 1000, "trusted")


def _write_layer(
    root: Path, tag: str, rows: list[tuple], *, base: str | None = None, mode: str | None = None
) -> Path:
    """Publish a release with a real manifest.json and a hive partition."""
    layer = root / "exported" / tag / "market" / "daily_bar"
    target = layer / "trade_year=2022" / "trade_month=05"
    target.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(":memory:")
    con.execute(
        "CREATE TABLE t (symbol VARCHAR, trade_date DATE, adjust_type VARCHAR, "
        "close DOUBLE, open DOUBLE, volume DOUBLE, amount DOUBLE, quality_status VARCHAR)"
    )
    con.executemany("INSERT INTO t VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
    con.execute(
        f"COPY (SELECT * FROM t ORDER BY ALL) "
        f"TO '{(target / 'data_0.parquet').as_posix()}' (FORMAT PARQUET)"
    )
    con.close()
    file = target / "data_0.parquet"
    rel = file.relative_to(layer).as_posix()
    (layer / "manifest.json").write_text(
        json.dumps({
            "schema": "market",
            "table": "daily_bar",
            "release_tag": tag,
            "files": [{
                "path": f"{tag}\\market\\daily_bar\\" + rel.replace("/", "\\"),
                "sha256": hashlib.sha256(file.read_bytes()).hexdigest(),
            }],
        }),
        encoding="utf-8",
    )
    summary: dict = {"release_tag": tag, "all_ok": True}
    if base:
        summary["base_release_tag"] = base
    if mode:
        summary["tables"] = [{"schema": "market", "table": "daily_bar", "mode": mode}]
    (root / "exported" / tag / "export_summary.json").write_text(
        json.dumps(summary), encoding="utf-8"
    )
    return layer


def _write_summary(root: Path, tag: str, *, base: str | None, all_ok: bool = True) -> None:
    release = root / "exported" / tag
    release.mkdir(parents=True, exist_ok=True)
    summary: dict = {"release_tag": tag, "all_ok": all_ok}
    if base:
        summary["base_release_tag"] = base
    (release / "export_summary.json").write_text(
        json.dumps(summary), encoding="utf-8"
    )


@pytest.fixture
def warm_root(tmp_path: Path) -> Path:
    root = tmp_path / "warm"
    (root / "exported").mkdir(parents=True)
    return root


def test_default_release_tag_is_the_original_pinned_parent() -> None:
    """The default must stay byte-for-byte reproducible for #89-94."""
    assert replay.DEFAULT_RELEASE_TAG == "20261021-1800"
    assert replay.BASELINE == "20261024-selfevo-seg2022-ext16"


def test_verified_files_covers_every_layer_and_rejects_drift(warm_root: Path) -> None:
    _write_layer(warm_root, "r0", [_row("N0000.SZ", _FIRST, 10.0)])
    _write_layer(warm_root, "r1", [_row("D0000.SZ", _FIRST, 20.0)], base="r0", mode="delta")
    store = WarmLayerStore(warm_root)

    files = replay.verified_files(store, "r1")
    assert len(files) == 2
    assert {Path(p).parents[4].name for p in files} == {"r0", "r1"}
    for path, checksum in files.items():
        with Path(path).open("rb") as fh:
            assert hashlib.file_digest(fh, "sha256").hexdigest() == checksum

    child_file = next(p for p in files if "r1" in p)
    with Path(child_file).open("ab") as fh:
        fh.write(b"drift")
    with pytest.raises(ValueError, match="market checksum mismatch"):
        replay.verified_files(store, "r1")


def test_baseline_anchor_uses_dependency_membership(warm_root: Path) -> None:
    _write_layer(warm_root, "r0", [_row("N0000.SZ", _FIRST, 10.0)])
    _write_layer(warm_root, "r1", [_row("D0000.SZ", _FIRST, 20.0)], base="r0", mode="delta")
    _write_summary(warm_root, replay.BASELINE, base="r0")
    store = WarmLayerStore(warm_root)

    replay.check_baseline_anchor(store, "r1")

    _write_summary(warm_root, replay.BASELINE, base="unrelated")
    with pytest.raises(ValueError, match="baseline anchor outside"):
        replay.check_baseline_anchor(store, "r1")

    _write_summary(warm_root, replay.BASELINE, base="r0", all_ok=False)
    with pytest.raises(ValueError, match="unexpected baseline parent"):
        replay.check_baseline_anchor(store, "r1")


def test_warm_view_reads_95_new_bars_without_rewriting_parent(warm_root: Path) -> None:
    """Acceptance 4: new release exposes 95 delisted bars, parent history intact.

    A delta release is a full-table COPY marked delta, so ``QUALIFY`` lets the
    newest layer override overlapping keys. Row count alone cannot prove that
    parent history survived: overlapping keys are therefore compared field by
    field against their expected (newest) values.
    """
    parent_rows = [_row(f"N{i:04d}.SZ", _FIRST, 10.0 + i) for i in range(100)]
    delisted_rows = [_row(f"D{i:04d}.SZ", _FIRST, 50.0 + i) for i in range(95)]
    overridden = [
        _row("N0000.SZ", _FIRST, 999.0),
        _row("N0001.SZ", _FIRST, 998.0),
    ]
    extra = [_row("D9999.SZ", _SECOND, 77.0)]
    _write_layer(warm_root, "r0", parent_rows)
    _write_layer(warm_root, "r1", delisted_rows + overridden + extra, base="r0", mode="delta")
    store = WarmLayerStore(warm_root)

    sql = replay.warm_daily_bar_view(store, "r1")
    assert "ctrl." not in sql  # attach_control=False: no duplicate ATTACH / view clash
    with duckdb.connect(":memory:") as con:
        con.execute("CREATE SCHEMA market")
        con.execute(sql)
        view = con.execute(
            "SELECT symbol, trade_date, adjust_type, close, open, volume, amount, "
            "quality_status FROM market.daily_bar"
        ).fetchall()

    # Three-key dedup: parent + genuinely new keys, no duplicated observations.
    assert len(view) == len({(r[0], r[1], r[2]) for r in view})
    assert len(view) == len(parent_rows) + len(delisted_rows) + len(extra)
    by_key = {(r[0], r[1], r[2]): r for r in view}

    delisted = [r[0] for r in view if r[0].startswith("D")]
    assert len(delisted) == 96  # 95 window delisted + 1 extra new key

    # Parent-only keys keep every parent field, not just the business key.
    for row in parent_rows[2:]:
        assert by_key[(row[0], row[1], row[2])] == row

    # Overlapping keys are the newest layer's values, field by field.
    for row in overridden:
        assert by_key[(row[0], row[1], row[2])] == row

    for row in delisted_rows + extra:
        assert by_key[(row[0], row[1], row[2])] == row
