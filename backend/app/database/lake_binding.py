"""Read-only file bindings for the sealed DuckLake 131 generation.

Persistent DuckDB views cannot depend on an ATTACH in a different session.
Only this immutable, reconciled snapshot has a file projection. Never use the
latest catalog, discover partitions by glob, or give a writer a lake directory.
"""

from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from pathlib import Path

from app.database.control_archive import FACTOR, STATUS

QFQ = "market.prices_qfq"
TAG = "20261222-1540-coverage-refresh"
GENERATION = Path("research_lake/20261226-v1")
MARKER = ".ducklake-131"
READY = "c947a565267ead7145f2bddd1acf8051176220ea3b6aa975a63f1663d2c2c2fc"
MANIFEST = "a6a5b6b63809665e8e9b8d94d18ffeb4669bcc91ab42d40f0591b48d64376f50"
ROWS = {FACTOR: 42_853_738, STATUS: 11_241_099, QFQ: 10_611_926}
# Fixed membership of the 20261222 control export. In particular, the seven
# quarantined industry runs remain accessible only in their original history.
MEMBERS = """trade_date BETWEEN DATE '2026-09-30' AND DATE '2026-12-21'
    AND run_id IS NOT NULL AND run_id NOT IN (390,391,462,1249,1250,1323,1414)"""


@lru_cache(maxsize=4096)
def _digest(path: Path, stamp: tuple) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify(path: Path, expected: str, size: int | None = None):
    stat = path.stat()
    stamp = (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    if (path.resolve() != path.absolute() or path.is_symlink()
            or (size is not None and stat.st_size != size) or _digest(path, stamp) != expected):
        raise ValueError(f"changed DuckLake dependency: {path}")


def receipt(data: Path):
    root = data / GENERATION
    if (root / "catalog.ducklake.wal").exists():
        raise ValueError("unsealed DuckLake catalog WAL")
    ready = (root / "READY.json").read_bytes()
    if hashlib.sha256(ready).hexdigest() != READY or root.resolve() != root.absolute():
        raise ValueError("unrecognized DuckLake generation")
    info = json.loads(ready)
    if info["snapshot"] != 131:
        raise ValueError("wrong DuckLake snapshot")
    verify(root / "catalog.ducklake", info["catalog"])
    verify(root / "source.json", info["source"])
    return info


def files(data: Path, table: str) -> list[str]:
    if table not in ROWS:
        raise ValueError(table)
    prefix = table.replace(".", "/") + "/"
    result = []
    for name, (size, digest) in sorted(receipt(data)["files"].items()):
        if name.startswith(prefix):
            file = data / GENERATION / "files" / name
            verify(file, digest, size)
            result.append(file.absolute().as_posix())
    if len(result) != {QFQ: 15, STATUS: 11, FACTOR: 21}[table]:
        raise ValueError("incomplete lake binding")
    return result


def sql_path(paths: str | list[str]) -> str:
    if isinstance(paths, str):
        return "'" + paths.replace("'", "''") + "'"
    return "[" + ",".join(map(sql_path, paths)) + "]"


def projection(data: Path, table: str) -> str:
    scan = f"read_parquet({sql_path(files(data, table))}, hive_partitioning=false)"
    if table == FACTOR:
        return f"(SELECT * FROM {scan} WHERE {MEMBERS})"
    return scan


def marker(table: str) -> bytes:
    return f"{READY} {table}\n".encode()


def binding(folder: Path, table: str) -> Path | None:
    folder = folder.absolute()
    flag = folder / MARKER
    if not flag.exists():
        return None
    if flag.is_symlink() or flag.read_bytes() != marker(table):
        raise ValueError(f"wrong DuckLake binding: {folder}")
    if table == FACTOR:
        data = folder.parents[4]
        if folder != data / "warm" / "exported" / TAG / "factor/factor_value":
            raise ValueError("invalid factor binding")
        verify(folder / "manifest.json", MANIFEST)
    elif table == QFQ and folder.parent.name == "curated" and folder.parent.parent.name == "warm":
        data = folder.parents[2]
    else:
        raise ValueError(f"invalid binding location: {folder}")
    if next(folder.rglob("*.parquet"), None) is not None:
        raise ValueError(f"mixed local and shared contents: {folder}")
    files(data, table)
    return data


def published_prices(primary: Path) -> Path:
    if primary.exists() or primary.name != "prices_qfq":
        return primary
    replacing = sorted(
        (p for p in primary.parent.glob(".prices_qfq.replacing-*") if p.is_dir()),
        key=lambda path: path.stat().st_mtime,
    )
    if replacing:
        return replacing[-1]
    backups = sorted(p for p in primary.parent.glob("prices_qfq.backup-*") if p.is_dir())
    return backups[-1] if backups else primary


def qfq_files(folder: Path) -> str | list[str]:
    data = binding(folder, QFQ)
    return files(data, QFQ) if data else (folder / "**/*.parquet").as_posix()


def layer_scan(folder: Path, *, union_by_name: bool = False) -> str:
    from app.database import incremental_members, parquet_registry, shared_lake

    if entry := shared_lake.binding(folder):
        return entry[1]
    if data := binding(folder, FACTOR):
        return projection(data, FACTOR)
    options = ", union_by_name=true" if union_by_name else ""
    paths = parquet_registry.registered(folder)
    manifest = folder / "manifest.json"
    if paths and manifest.is_file():
        ref = json.loads(manifest.read_bytes()).get("frozen_members")
        if ref is not None:
            name = folder.parent.name + "." + folder.name
            scan = f"read_parquet({sql_path(paths)}, hive_partitioning=false)"
            return incremental_members.restore(folder.absolute().parents[4], name, scan, ref)
    pattern = sql_path(paths or folder.as_posix() + '/**/*.parquet')
    return f"read_parquet({pattern}, hive_partitioning=true{options})"


def original(data: Path) -> dict:
    receipt(data)
    return json.loads((data / GENERATION / "source.json").read_bytes())


def factor_layer(folder: Path):
    if data := binding(folder, FACTOR):
        return next(layer for layer in original(data)["layers"][FACTOR] if layer["tag"] == TAG)
    return None


def read_control(path: str | Path):
    """Give native readers a verified handle without ever creating a missing file."""
    import duckdb

    from app.utils.duckdb_write_lock import assert_stable

    file = Path(path).resolve()
    assert_stable(file.parent)
    con = duckdb.connect(str(file), read_only=True)
    try:
        validate_control(con)
        return con
    except BaseException:
        con.close()
        raise


def validate_control(con, catalog: str | None = None):
    """Called on opening a control connection, including a warm ATTACH."""
    if catalog is None:
        con.execute("SELECT current_database()")
        catalog = con.fetchone()[0]
    from app.database.shared_lake import validate_evidence

    con.execute("""
        SELECT path,EXISTS (
            SELECT 1 FROM duckdb_tables() WHERE database_name=? AND
            schema_name='control_archive' AND table_name='files')
        FROM duckdb_databases() WHERE database_name=?
    """, [catalog, catalog])
    test = con.fetchone()
    if not test or not test[0]:
        return
    from app.database import market_history

    validate_evidence(con, catalog, Path(test[0]).absolute().parent)
    market_history.validate(con, catalog, Path(test[0]).absolute().parent)
    if not test[1]:
        return
    quoted = '"' + catalog.replace('"', '""') + '"'
    con.execute(
        f"SELECT name,path,sha256,row_count,owner_db FROM {quoted}.control_archive.files"
    )
    entries = con.fetchall()
    if not any(row[2] == READY or row[1].endswith("READY.json") for row in entries):
        return
    owner = Path(test[0]).absolute()
    data = owner.parent
    expected = (data / GENERATION / "READY.json").as_posix()
    if sorted(entries) != sorted(
        (key, expected, READY, ROWS[key], owner.as_posix()) for key in (STATUS, FACTOR)
    ):
        raise ValueError("unexpected shared control owner or manifest")
    for table in (STATUS, FACTOR):
        files(data, table)


def control_views(data: Path, deltas: dict[str, Path] | None = None) -> dict[str, str]:
    def base(table):
        scan = projection(data, table)
        if not deltas:
            return scan
        delta = sql_path(deltas[table].as_posix())
        return (f"(SELECT * FROM {scan} UNION ALL BY NAME "
                f"SELECT * FROM read_parquet({delta}, hive_partitioning=false))")

    return {
        "control_archive.visible_factor": (
            f"SELECT * FROM {base(FACTOR)} "
            "ANTI JOIN control_archive.masked_factor USING (id)"
        ),
        STATUS: (
            f"SELECT * FROM {STATUS}_hot UNION ALL BY NAME "
            f"SELECT * FROM {base(STATUS)}"
        ),
    }
