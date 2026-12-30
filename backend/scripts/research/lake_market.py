"""Explicit, context-local frozen research reader. The default stays on the source."""

from contextlib import contextmanager
from contextvars import ContextVar

from scripts.research import lake_inputs as src
from scripts.research.migrate_research_lake import attach, matches_ready_source, verify_ready

_active = ContextVar("pure_snapshot", default=None)


@contextmanager
def snapshot():
    """Check both the generation and original dependency identity before and after use."""
    if _active.get() is not None:
        raise ValueError("nested research snapshots")
    evidence = verify_ready()
    with src.source() as con:
        initial = src.inventory(con)
        if not matches_ready_source(initial, evidence):
            raise ValueError("source control or release changed")
        token = _active.set(evidence["snapshot"])
        try:
            yield evidence["snapshot"]
            if (
                verify_ready() != evidence
                or src.checkpoint_hash(src.inventory(con)) != src.checkpoint_hash(initial)
            ):
                raise ValueError("source or lake changed during replay")
        finally:
            _active.reset(token)


def install(con, release_tag, *, current_keys=False):
    """Use a single immutable catalog for all stock, status and #89–94 replay inputs."""
    version = _active.get()
    if version is None:
        return False
    if release_tag != src.TAG:
        raise ValueError("wrong warm release for frozen snapshot")
    attach(con, src.ROOT, snapshot=version)
    con.execute("""
        ATTACH ':memory:' AS control;
        ATTACH ':memory:' AS history;
        CREATE SCHEMA history.strategy;
        CREATE VIEW history.strategy.backtest_run AS FROM lake.strategy.backtest_run;
        CREATE SCHEMA control.market;
        CREATE SCHEMA market;
        CREATE SCHEMA fundamental;
        CREATE SCHEMA factor;
    """)
    for name in src.KEYS:
        schema, table = name.split(".")
        if schema == "strategy":
            continue
        sql = f"FROM lake.{name}"
        if current_keys and name in src.WARM:
            sql += f" UNION ALL FROM lake.tail.{table}"
        con.execute(f"CREATE VIEW {name} AS {sql}")
        if schema == "market":
            con.execute(f"CREATE VIEW control.{name} AS {sql}")
    con.execute("CREATE VIEW security AS FROM market.security")
    return True
