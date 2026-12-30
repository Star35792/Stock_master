import hashlib
import json
from io import BytesIO
from pathlib import Path
from urllib.error import URLError

import duckdb
import pytest

from app.config.settings import settings
from app.data_sources import hithink_dump as vendor
from app.database import shared_lake
from app.database.vendor_projection import TAG, projection
from app.repositories.raw.daily_bar_import import RawDailyBarImportRepository
from scripts.maintenance.vendor_projection import build


def _respond(monkeypatch, payload):
    replies = iter([b'{"code":0,"data":{"presigned_url":"https://example.invalid/v1"}}', payload])

    def fake(*args, **kwargs):
        body = next(replies)
        if isinstance(body, Exception):
            raise body
        return BytesIO(body)

    monkeypatch.setattr(vendor, "urlopen", fake)


@pytest.mark.parametrize("kind", [
    vendor.HithinkDumpKind.RECENT_DAILY, vendor.HithinkDumpKind.ADJUSTMENT_FACTORS,
])
def test_registered_download_keeps_immutable_seed_on_revision_and_reversion(
    tmp_path, monkeypatch, kind,
):
    from app.database import parquet_registry

    cache = tmp_path / "hithink_dumps"
    cache.mkdir()
    target = cache / (kind.value + ".parquet")
    anchor = tmp_path / parquet_registry.ROOT / "seeds" / target.name
    anchor.parent.mkdir(parents=True)
    anchor.write_bytes(b"original")
    target.hardlink_to(anchor)
    source = vendor.HithinkDumpDataSource(api_key="dummy", cache_dir=cache)
    for body in (b"original", b"revised", b"revised", b"original"):
        _respond(monkeypatch, body)
        assert source.download(kind).path == target
        assert target.read_bytes() == body
        assert target.samefile(anchor) == (body == b"original")
        assert anchor.read_bytes() == b"original"
        assert not list(cache.glob("*.part"))


@pytest.mark.parametrize("kind", [
    vendor.HithinkDumpKind.RECENT_DAILY, vendor.HithinkDumpKind.ADJUSTMENT_FACTORS,
])
def test_custom_cache_never_replaces_registered_evidence(tmp_path, monkeypatch, kind):
    from app.database import parquet_registry as reg

    monkeypatch.setattr(vendor, "urlopen", lambda *a, **k: pytest.fail("unexpected download"))
    for cache in [tmp_path / reg.ROOT / "seeds",
                  *(tmp_path / "hithink_dumps" / sub for sub in reg.BOUNDED)]:
        cache.mkdir(parents=True)
        evidence = cache / f"{kind.value}.parquet"
        evidence.write_bytes(b"sealed")
        source = vendor.HithinkDumpDataSource(api_key="dummy", cache_dir=cache / ".." / cache.name)
        with pytest.raises(vendor.HithinkFinanceError, match="evidence"):
            source.download(kind)
        assert evidence.read_bytes() == b"sealed"


def test_download_keeps_original_and_rotates_only_one_cache(tmp_path, monkeypatch):
    source = vendor.HithinkDumpDataSource(api_key="dummy", cache_dir=tmp_path)
    seed = tmp_path / "daily-k.parquet"
    for content in (b"original", b"original", b"revision", b"revision 2", b"original"):
        _respond(monkeypatch, content)
        result = source.download(vendor.HithinkDumpKind.FULL_DAILY)
        assert result.path == vendor.latest_full_daily(tmp_path)
        assert result.path.read_bytes() == content
        assert seed.read_bytes() == b"original"
        assert len(list(tmp_path.glob("*.parquet"))) == (1 if content == b"original" else 2)
    _respond(monkeypatch, URLError("interrupted"))
    with pytest.raises(vendor.HithinkFinanceError):
        source.download(vendor.HithinkDumpKind.FULL_DAILY)
    assert not list(tmp_path.glob("*.part"))
    assert seed.read_bytes() == b"original"


def _fixture(c, data: Path):
    dump = data / "hithink_dumps/daily-k.parquet"
    dump.parent.mkdir(parents=True)
    folder = data / "warm/exported" / TAG / "raw/daily_bar"
    folder.mkdir(parents=True)
    c.execute("""
        CREATE TABLE input AS
        SELECT '600000.SH' thscode, 'CNY' currency, '1d' AS "interval", 'none' adjusted,
               epoch_ms(day::TIMESTAMP)-28800000 date_ms,
               10.0::DOUBLE open_price, 11.0::DOUBLE high_price, 9.0::DOUBLE low_price,
               10.25::DOUBLE close_price, 200::DOUBLE volume, 2050::DOUBLE turnover
        FROM (VALUES ('2026-07-22'),('2026-07-23'),('2026-07-24')) t(day)
    """)
    c.execute("COPY input TO ? (FORMAT PARQUET, COMPRESSION UNCOMPRESSED)", [str(dump)])
    c.execute("""
        CREATE TABLE original AS
        SELECT IF(day=22,NULL,day)::BIGINT id, IF(day=22,5818,17)::BIGINT batch_id,
               'hithink_finance_dump' source_name, 'vendor' source_type, 40 source_priority,
               thscode symbol, thscode raw_symbol, 'stock' security_type, dt trade_date,
               adjusted adjust_type, open_price::DECIMAL(18,4) AS open,
               high_price::DECIMAL(18,4) AS high, low_price::DECIMAL(18,4) AS low,
               close_price::DECIMAL(18,4) AS close, NULL::DECIMAL(18,4) pre_close,
               NULL::DECIMAL(18,4) change_amount, NULL::DECIMAL(12,6) pct_change,
               volume::DECIMAL(24,4) AS volume, turnover::DECIMAL(24,4) AS amount,
               NULL::DECIMAL(12,6) turnover_rate, NULL::DECIMAL(12,6) amplitude,
               payload raw_payload, sha256(payload::VARCHAR) row_hash,
               TIMESTAMPTZ '2026-10-27 04:25:09.971957+00' imported_at,
               NULL::DECIMAL(18,4) limit_up, NULL::DECIMAL(18,4) limit_down,
               false is_suspended, NULL::VARCHAR special_treatment_status
        FROM (SELECT z.*, epoch_ms(date_ms+28800000)::DATE AS dt, day(dt) AS day,
                     to_json(z) AS payload FROM input z) t
        WHERE day <> 24
    """)
    c.execute("""
        INSERT INTO original
        SELECT * REPLACE (99 AS id, 18 AS batch_id, '{"revised":true}'::JSON AS raw_payload,
                          sha256('{"revised":true}') AS row_hash)
        FROM original WHERE id=23
    """)
    c.execute("COPY original TO ? (FORMAT PARQUET, COMPRESSION UNCOMPRESSED)",
              [str(folder / "part.parquet")])
    c.execute("ATTACH ':memory:' AS vault")
    scans = {name: f"vault.main.{name}" for name in build(c)}
    return folder, dump, projection(data, scans)


def test_exact_versions_and_null_ids_avoid_reimport_but_keep_new_content(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data = tmp_path / "data"
    data.mkdir()
    db = data / "stock_master.duckdb"
    monkeypatch.setattr(settings, "metadata_db_path", str(db))
    with duckdb.connect(str(db)) as c:
        c.execute("SET TimeZone='America/New_York'")
        folder, dump, projected = _fixture(c, data)
        for left, right in (("original", projected), (projected, "original")):
            assert c.execute(f"FROM {left} EXCEPT ALL FROM {right}").fetchall() == []
        c.execute("CREATE SCHEMA raw")
        c.execute("CREATE TABLE raw.daily_bar AS FROM original WHERE false")
        (data / "shared-v3-transition.json").write_text("{}", encoding="utf8")
        repo = RawDailyBarImportRepository()

        def collect(batch):
            return repo.bulk_import_hithink_daily_dump(
                c, batch_id=batch, source_name="hithink_finance_dump",
                source_type="vendor", path=dump,
            )

        with pytest.raises(ValueError, match="missing shared binding"):
            collect(199)
        (folder / shared_lake.MARKER).touch()

        def binding(path):
            assert path == folder
            return {}, projected

        monkeypatch.setattr(shared_lake, "binding", binding)
        # The last vendor date wasn't present in the sealed import.
        assert collect(200).inserted_count == 1
        assert collect(201).skipped_count == 3
        dump = tmp_path / "revision.parquet"
        c.execute("""
            COPY (SELECT * REPLACE (10.40::DOUBLE AS close_price) FROM input ORDER BY date_ms
                  LIMIT 1) TO ? (FORMAT PARQUET, COMPRESSION UNCOMPRESSED)
        """, [str(dump)])
        assert collect(202).inserted_count == 1
        assert collect(203).inserted_count == 0
        assert c.sql("SELECT batch_id FROM raw.daily_bar ORDER BY 1").fetchall() == [(200,), (202,)]
        assert c.sql("SELECT count(*) FROM original").fetchone() == (3,)
        # A conflicting observation in a later time slice must reject the entire
        # input before an otherwise acceptable earlier slice can write to raw.
        dump = tmp_path / "conflict.parquet"
        c.execute("""
            COPY (
                SELECT * REPLACE (11.0::DOUBLE AS close_price) FROM input
                UNION ALL
                SELECT * REPLACE (date_ms+15552000000 AS date_ms) FROM input
                UNION ALL
                SELECT * REPLACE (date_ms+15552000000 AS date_ms, 12.0::DOUBLE AS close_price)
                FROM input
            ) TO ? (FORMAT PARQUET, COMPRESSION UNCOMPRESSED)
        """, [str(dump)])
        with pytest.raises(ValueError, match="conflicting business keys"):
            collect(204)
        assert c.sql("SELECT count(*) FROM raw.daily_bar").fetchone() == (2,)

        # After a hot row is archived and removed from the control window,
        # a repeat still sees it in the newest successful raw release.
        new = folder.parents[2] / "20261231-raw"
        target = new / "raw/daily_bar"
        target.mkdir(parents=True)
        c.execute("COPY raw.daily_bar TO ? (FORMAT PARQUET)", [str(target / "part.parquet")])
        (new / "export_summary.json").write_text(
            '{"all_ok":true,"tables":[{"schema":"raw","table":"daily_bar","mode":"delta"}]}'
        )
        part = target / "part.parquet"
        (target / "manifest.json").write_text(json.dumps({
            "row_count": 2, "files": [{"path": "20261231-raw/raw/daily_bar/part.parquet",
                                      "size": part.stat().st_size,
                                      "sha256": hashlib.sha256(part.read_bytes()).hexdigest()}],
        }))
        monkeypatch.setattr(shared_lake, "binding", lambda p: binding(p) if p == folder else None)
        c.execute("DELETE FROM raw.daily_bar")
        dump = tmp_path / "revision.parquet"
        assert collect(205).inserted_count == 0
        assert c.sql("SELECT count(*) FROM raw.daily_bar").fetchone() == (0,)

        (new / "export_summary.json").write_text(
            '{"all_ok":true,"tables":[],"base_release_tag":"bad-parent"}'
        )
        parent = new.parent / "bad-parent"
        parent.mkdir()
        (parent / "export_summary.json").write_text('{"all_ok":false,"tables":[]}')
        with pytest.raises(ValueError, match="unverified warm parent"):
            collect(206)
