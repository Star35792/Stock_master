"""Offline builders for the third generation. Never append to an approved lake."""

from __future__ import annotations

import json
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

import duckdb

from app.database import lake_binding as sealed
from app.utils.duckdb_write_lock import duckdb_write_lock
from scripts.maintenance.control_archive_checks import digest, literal
from scripts.maintenance.parquet_control_plane import _configure
from scripts.maintenance.share_ducklake import DATA, DB, _locked_inventory, migration, src

ROOT = DATA / "shared_lake/v3"
CATALOG = ROOT / "catalog.ducklake"
MASTER = "280254b94017f13cf0042c01712c306f625f436363a38b1f754126006c4dc2d1"
PREVIOUS = "a849a71b91e70a0d82cec810548db9e315b74208433a2ead0a82740942397da5"
DUMP = "8b9b4471793fbaaa1d0cd86336d53f84858aea93e34aac9f668d4881d1571cf5"


def baseline():
    if (not Path("app/repositories/warm_layer.py").is_file()
            or DATA.resolve() != DATA or ROOT.resolve() != ROOT):
        raise ValueError("run from backend with physical data directory")
    if digest(DB) != MASTER or src.checkpoint_hash(_locked_inventory()) != PREVIOUS:
        raise ValueError("changed control, history, or warm dependencies")
    if migration.verify_ready()["snapshot"] != 131:
        raise ValueError("unverified generation")
    sealed.verify(DATA / "hithink_dumps/daily-k.parquet", DUMP)
    if shutil.disk_usage(DATA).free < 32 << 30:
        raise OSError("insufficient scratch")


@contextmanager
def writer():
    if ROOT.resolve() != ROOT or (ROOT / "READY.json").exists():
        raise ValueError("not an unsealed build")
    ROOT.mkdir(parents=True, exist_ok=True)
    with duckdb_write_lock(ROOT / "build.lock", timeout_seconds=0), \
            tempfile.TemporaryDirectory(dir=ROOT, prefix=".work-") as tmp, duckdb.connect() as c:
        if digest(DB) != MASTER or (ROOT / "READY.json").exists():
            raise ValueError("unexpected source or destination")
        _configure(c, DB, Path(tmp))
        c.execute("SET threads=2; SET TimeZone='UTC'; LOAD ducklake")
        c.execute(
            f"ATTACH 'ducklake:{CATALOG.as_posix()}' AS vault "
            f"(DATA_PATH {literal(ROOT / 'files')}, DATA_INLINING_ROW_LIMIT 0)"
        )
        c.execute("CALL ducklake_set_option('vault','parquet_compression','uncompressed')")
        yield c


def build_part(part):
    if part == "evidence":
        from scripts.maintenance.evidence_parts import build
    elif part == "vendor":
        from scripts.maintenance.vendor_projection import build
    elif part == "versions":
        from scripts.maintenance.version_members import build
    else:
        raise ValueError(part)
    with writer() as c:
        names = build(c)
        for name in names:
            rows = c.execute(f"SELECT count(*) FROM vault.main.{name}").fetchone()[0]
            print(name, rows, flush=True)
        print("bytes", sum(f.stat().st_size for f in ROOT.rglob("*.parquet")), flush=True)


def write_json(path, payload):
    with path.open("x", encoding="utf8") as handle:
        json.dump(payload, handle, sort_keys=True, separators=(",", ":"))
