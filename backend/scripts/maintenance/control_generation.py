"""Build or publish a reconciled control file. A transition always changes a single owner."""

import json
import tempfile
from contextlib import ExitStack
from pathlib import Path

import duckdb

from app.database import lake_binding
from scripts.maintenance import lake_generation as gen
from scripts.maintenance.control_archive_checks import SharedArchive, archive_files, digest, literal
from scripts.maintenance.publish_vault import _move
from scripts.maintenance.share_ducklake import DATA, DB, bodies


def candidate(root):
    return DATA / f"{DB.stem}.{root.name}-candidate"


def build(root, replace, excluded):
    target = candidate(root)
    if target.exists() or target.is_symlink():
        raise FileExistsError(target)
    with tempfile.TemporaryDirectory(dir=DATA, prefix=".control-") as tmp:
        path = Path(tmp) / "candidate.duckdb"
        with gen.scratch(root) as c:
            c.execute("SET threads=1")
            if not isinstance(archive_files(c, "src", DB), SharedArchive):
                raise ValueError("expected shared control layout")
            c.execute(f"ATTACH {literal(path)} AS dst")
            c.execute("COPY FROM DATABASE src TO dst (SCHEMA)")
            c.execute("USE dst")
            replace(c)
            tables = {row[0] for row in c.execute("""
                SELECT schema_name || '.' || table_name FROM duckdb_tables()
                WHERE database_name='src' AND NOT internal
            """).fetchall()}
            if not excluded.issubset(tables):
                raise ValueError("missing source tables")
            for name in sorted(tables - excluded):
                if not all(p.isidentifier() for p in name.split(".")):
                    raise ValueError("unexpected table name")
                c.execute(f"INSERT INTO dst.{name} BY NAME SELECT * FROM src.{name}")
            c.execute("CHECKPOINT dst")
        bodies._stamp(path)
        path.rename(target)
    print("control candidate", target.name, target.stat().st_size, flush=True)


def _archive(db, extra):
    with duckdb.connect() as c:
        c.execute("SET threads=1")
        c.execute(f"ATTACH {literal(db)} AS ctrl (READ_ONLY)")
        if not isinstance(archive_files(c, "ctrl", DB), SharedArchive):
            raise ValueError("missing shared archive")
        if db == DB:
            lake_binding.validate_control(c, "ctrl")
        for name, expected in extra.items():
            if c.execute(f"SELECT count(*) FROM ctrl.{name}").fetchone() != (expected,):
                raise ValueError(f"unexpected control count for {name}")


def switch(root, info, ready, inventory, counts):
    hold = DATA / f".retiring-{root.name}"
    receipt = DATA / f"shared-{root.name}-transition.json"
    staged = candidate(root)
    if any(p.exists() or p.is_symlink() for p in (hold, receipt)):
        raise FileExistsError("unresolved or completed transition")
    for path in (DB, staged):
        bodies._stamp(path)
        if path.resolve() != path or path.stat().st_nlink != 1:
            raise ValueError("redirected or linked control")
    if ([staged.stat().st_size, digest(staged)] != info["candidate"]
            or digest(DB) != info["master"]):
        raise ValueError("unapproved candidate or changed master")
    _archive(staged, counts)
    gen.idle()
    with ExitStack() as undo:
        hold.mkdir()
        undo.callback(hold.rmdir)
        held = hold / DB.name
        _move(undo, DB, held)
        _move(undo, staged, DB)
        gen.source(inventory)
        _archive(DB, counts)
        if digest(held) != info["master"]:
            raise ValueError("unexpected retired control")
        result = dict(previous_inventory=info["previous"], inventory=inventory, ready=ready,
                      source=info["master"], candidate=info["candidate"],
                      retired_bytes=held.stat().st_size)
        with receipt.open("x", encoding="utf8") as stream:
            undo.callback(receipt.unlink)
            json.dump(result, stream, sort_keys=True, indent=2)
        undo.pop_all()
    if held.resolve() != held or held.stat().st_nlink != 1:
        raise ValueError("retired control changed")
    held.unlink()
    hold.rmdir()
    return result


def verify_schema(c, root, install):
    """Compare against a fresh schema, including canonicalized SQL after reopening."""
    from scripts.maintenance import evidence_parts

    previous = c.execute("SELECT current_database()").fetchone()[0]
    with tempfile.TemporaryDirectory(dir=root, prefix=".schema-") as tmp:
        path = Path(tmp) / "schema.duckdb"
        c.execute(f"ATTACH {literal(path)} AS expected")
        try:
            c.execute("COPY FROM DATABASE src TO expected (SCHEMA); USE expected")
            install(c)
            c.execute("CHECKPOINT expected")
        finally:
            c.execute("USE " + '"' + previous.replace('"', '""') + '"')
            c.execute("DETACH expected")
        c.execute(f"ATTACH {literal(path)} AS expected (READ_ONLY)")
        try:
            desired = evidence_parts._inventory(c, "expected")
            actual = evidence_parts._inventory(c, "dst")
            for kind in desired:
                if desired[kind] != actual[kind]:
                    changed = desired[kind].items() ^ actual[kind].items()
                    raise ValueError(f"unexpected {kind}: {sorted({k for k, v in changed})}")
        finally:
            c.execute("DETACH expected")
