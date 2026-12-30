"""Build exact old-version exceptions against the immutable DuckLake 131 snapshot."""

from pathlib import Path

from app.database import version_members as vm
from app.database.lake_binding import sql_path


def original(data, key):
    folder = data / "warm/exported" / key
    return f"read_parquet({sql_path(folder.as_posix() + '/**/*.parquet')}, hive_partitioning=false)"


def build(c):
    data = Path("data").absolute()
    names = []

    def save(name, query):
        c.execute(f"CREATE TABLE vault.main.{name} AS {query}")
        names.append(name)

    for key, name in vm.PATCHES.items():
        old, base = original(data, key), vm.subset(data, key)
        c.execute("DROP TABLE IF EXISTS temp.main.differences")
        for year in range(2012, 2027):
            scope = f"trade_date BETWEEN '{year}-01-01' AND '{year}-12-31'"
            stmt = "CREATE TEMP TABLE differences AS" if year == 2012 else "INSERT INTO differences"
            c.execute(f"""
                {stmt} SELECT a AS prior, b AS revised
                FROM (SELECT * FROM {old} WHERE {scope}) a
                FULL JOIN (SELECT * FROM {base} WHERE {scope}) b USING ({vm.KEYS[name]})
                WHERE a IS DISTINCT FROM b
            """)
        save(name + "_prior", "SELECT prior.* FROM differences WHERE prior.symbol IS NOT NULL")
        revised = "FROM differences WHERE revised.symbol IS NOT NULL"
        if c.execute(f"SELECT 1 {revised} LIMIT 1").fetchone():
            fields = ",".join("revised." + col for col in vm.KEYS[name].split(","))
            save(name + "_skip", f"SELECT {fields} {revised}")
        print("built", name, flush=True)
    for key, name in vm.EXCLUSIONS.items():
        old, base = original(data, key), vm.subset(data, key)
        save(name, f"SELECT x.id::INTEGER AS id FROM {base} x ANTI JOIN {old} y USING(id)")
    return names
