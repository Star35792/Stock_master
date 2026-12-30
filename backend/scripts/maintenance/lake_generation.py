"""Bounded, offline DuckLake builds and guarded local publication windows."""

import shutil
import tempfile
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

import duckdb

from app.database import lake_binding as lake
from app.utils.duckdb_write_lock import duckdb_write_lock
from scripts.maintenance.control_archive_checks import digest, literal
from scripts.maintenance.parquet_control_plane import _configure
from scripts.maintenance.share_ducklake import (
    DATA,
    DB,
    _locked_inventory,
    _readers_active,
    migration,
    src,
)
from scripts.maintenance.vault_build import write_json
from scripts.maintenance.verify_vault import catalog_inventory


def source(expected):
    if not Path("app/repositories/warm_layer.py").is_file() or DATA.resolve() != DATA:
        raise ValueError("run from backend with physical data directory")
    actual = _locked_inventory()
    if (src.checkpoint_hash(actual) != expected
            or not migration.matches_ready_source(actual, migration.verify_ready())):
        raise ValueError("unexpected control or historical inputs")
    return actual


@contextmanager
def build_lock(root, previous):
    if (root.resolve() != root or root.parent != DATA / "shared_lake"
            or (root / "READY.json").exists()):
        raise ValueError("not an unsealed generation")
    if shutil.disk_usage(DATA).free < 32 << 30:
        raise OSError("insufficient scratch")
    root.mkdir(exist_ok=True)
    with duckdb_write_lock(root / "build.lock", timeout_seconds=0):
        if (root / "READY.json").exists():
            raise FileExistsError("sealed generation")
        yield source(previous)


@contextmanager
def scratch(root, *, writer=False):
    with tempfile.TemporaryDirectory(dir=root, prefix=".check-") as tmp, duckdb.connect() as c:
        _configure(c, DB, Path(tmp))
        c.execute("SET threads=2; SET TimeZone='UTC'; SET preserve_insertion_order=false; "
                  "SET enable_progress_bar=false")
        if writer:
            catalog = root / "catalog.ducklake"
            if catalog.exists() or (root / "files").exists():
                raise FileExistsError("unexpected existing build")
            c.execute(f"LOAD ducklake; ATTACH {lake.sql_path('ducklake:' + catalog.as_posix())} "
                      f"AS vault (DATA_PATH {literal(root / 'files')}, DATA_INLINING_ROW_LIMIT 0)")
            c.execute("CALL ducklake_set_option('vault','parquet_compression','uncompressed')")
        yield c


def seal(root, info, key):
    state = source(info["previous"])
    if "candidate" in info:
        state["source"][DB.name] = info["candidate"]
    ready = root / "READY.json"
    write_json(ready, info)
    state[key] = digest(ready)
    return dict(ready=state[key], inventory=src.checkpoint_hash(state))


@contextmanager
def publish_lock(root, previous, wait_seconds):
    if root.resolve() != root or root.parent != DATA / "shared_lake":
        raise ValueError("unexpected generation")
    with ExitStack() as stack:
        stack.enter_context(duckdb_write_lock(root / "build.lock", timeout_seconds=0))
        deadline = time.monotonic() + wait_seconds
        while _readers_active():
            if time.monotonic() >= deadline:
                raise TimeoutError("active readers")
            time.sleep(2)
        for name in ("duckdb_write.lock", "research_write.lock"):
            stack.enter_context(duckdb_write_lock(DATA / name, timeout_seconds=0))
        yield source(previous)


def verify_catalog(root, info):
    with duckdb.connect() as c:
        current = catalog_inventory(c, root)
        if current != {k: info[k] for k in current}:
            raise ValueError("catalog changed")


def idle():
    if _readers_active():
        raise RuntimeError("new active reader")
