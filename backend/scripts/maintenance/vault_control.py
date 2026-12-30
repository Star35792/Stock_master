"""Prepare the reference-only control candidate without touching live files."""

import tempfile
from pathlib import Path

import duckdb

from app.database import shared_lake as shared
from app.database.json_bodies import BODY, HISTORY
from app.utils.duckdb_write_lock import duckdb_write_lock
from scripts.maintenance import evidence_parts
from scripts.maintenance.control_archive_checks import archive_files, digest, literal
from scripts.maintenance.vault_build import DATA, DB, MASTER, ROOT, _configure, baseline, write_json
from scripts.maintenance.verify_vault import inspect

CANDIDATE = DATA / "stock_master.v3-candidate"


def build(c, candidate, info):
    if not archive_files(c, "src", DB):
        raise ValueError("wrong archive layout")
    c.execute(f"ATTACH {literal(candidate)} AS dst")
    c.execute("COPY FROM DATABASE src TO dst (SCHEMA)")
    c.execute("USE dst")
    c.execute("SET threads=1")
    evidence_parts.install(c, shared.scans(DATA, info, evidence_only=True))
    names = {row[0] for row in c.execute("""
        SELECT schema_name || '.' || table_name FROM duckdb_tables()
        WHERE database_name='src' AND NOT internal
    """).fetchall()}
    for name in sorted(names - {BODY, HISTORY}):
        c.execute(f"INSERT INTO dst.{name} BY NAME SELECT * FROM src.{name}")
    c.execute("CHECKPOINT dst")


def verify(candidate, work):
    with duckdb.connect() as c:
        _configure(c, DB, work)
        c.execute("SET threads=1; SET TimeZone='UTC'")
        c.execute("SET preserve_insertion_order=false; SET memory_limit='11GB'")
        c.execute(f"ATTACH {literal(candidate)} AS dst (READ_ONLY)")
        result = evidence_parts.verify(c)
        print("evidence", result, flush=True)
        result["unchanged"] = evidence_parts.verify_refs(c)
        return result


def prepare():
    with duckdb_write_lock(ROOT / "build.lock", timeout_seconds=0):
        _prepare()


def _prepare():
    if CANDIDATE.exists() or CANDIDATE.is_symlink() or (ROOT / "READY.json").exists():
        raise FileExistsError("occupied generation")
    baseline()
    info = inspect()
    with tempfile.TemporaryDirectory(dir=DATA, prefix=".control-v3-") as tmp:
        work = Path(tmp)
        candidate = work / "candidate.duckdb"
        with duckdb.connect() as c:
            _configure(c, DB, work)
            build(c, candidate, info)
        print("candidate", candidate.stat().st_size, flush=True)
        info["proof"] = verify(candidate, work)
        if digest(DB) != MASTER:
            raise ValueError("source changed")
        with duckdb.connect() as c:
            c.execute(f"ATTACH {literal(candidate)} AS dst (READ_ONLY)")
            info["views"] = shared.view_digest(c, "dst")
        info["candidate"] = [candidate.stat().st_size, digest(candidate)]
        ready = work / "READY.json"
        write_json(ready, info)
        candidate.rename(CANDIDATE)
        try:
            ready.rename(ROOT / "READY.json")
        except BaseException:
            CANDIDATE.rename(candidate)
            raise
        print(info["candidate"], digest(ROOT / "READY.json"), flush=True)
