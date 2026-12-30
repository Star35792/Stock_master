"""Warm-layer storage abstraction.

Phase 2 of the storage split moves the four largest analytical tables out of
``stock_master.duckdb`` into partitioned Parquet files under
``data/warm/exported/<release_tag>/``.  ``WarmLayerStore`` exposes those
Parquet files through an in-memory DuckDB connection that keeps the original
``schema.table`` names usable, so existing SQL and research scripts keep working
without rewriting every query.

The connection layout is:

* ``:memory:`` database owns lightweight VIEWS named ``market.daily_bar``,
  ``market.adjustment_factor``, ``raw.daily_bar``, ``factor.factor_value`` that
  point at the exported Parquet files.
* The control-plane DuckDB file is ATTACHed as ``ctrl``.  All remaining tables
  (``market.security``, ``market.trading_calendar``, ``metadata.job_log``,
  ``strategy.backtest_run``, etc.) are exposed as local VIEWS that delegate to
  ``ctrl.<schema>.<table>``.
* A convenience view ``market.prices_qfq`` is also created pointing at
  ``data/warm/curated/prices_qfq`` so research scripts can read pre-computed
  forward-adjusted OHLCV directly.

Writes still go through the control-plane connection / SQLAlchemy session; the
warm layer is read-only by design.  This lets the main DuckDB file shrink once
historical rows are removed, while daily incremental writes stay on the familiar
ORM path.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

import duckdb

from app.config.settings import settings
from app.database import lake_binding as lake_files, parquet_registry, shared_lake

WARM_TABLES: frozenset[tuple[str, str]] = frozenset(
    {
        ("market", "daily_bar"),
        ("market", "adjustment_factor"),
        ("raw", "daily_bar"),
        ("factor", "factor_value"),
        ("raw", "corporate_action"),
        ("fundamental", "financial_statement"),
        ("raw", "financial_payload"),
        # Research-layer valuation history.  It lives in the ``research``
        # namespace on purpose: the rows are collected today for historical
        # dates, so they are *not* part of the trusted ``market`` consumption
        # layer and must not be picked up by generic valuation readers.
        ("research", "valuation_history"),
    }
)

# Explicit releases retain their original date-tail contract. The live view
# also needs corrections and backfills that are older than the exported tail.
_LIVE_KEYED_TABLES = frozenset(
    {
        ("market", "daily_bar"),
        ("market", "adjustment_factor"),
        ("factor", "factor_value"),
        ("fundamental", "financial_statement"),
        ("raw", "daily_bar"),
    }
)

WARM_TABLE_DATE_COLUMNS: dict[tuple[str, str], str] = {
    ("market", "daily_bar"): "trade_date",
    ("market", "adjustment_factor"): "trade_date",
    ("raw", "daily_bar"): "trade_date",
    ("factor", "factor_value"): "trade_date",
    ("raw", "corporate_action"): "ex_date",
    ("fundamental", "financial_statement"): "report_date",
    ("raw", "financial_payload"): "report_date",
    ("research", "valuation_history"): "trade_date",
}

# Business keys used when a delta release overlays an ancestor.  The newest
# release wins for the same key, while genuinely new historical rows from the
# parent remain visible.
WARM_TABLE_KEYS: dict[tuple[str, str], tuple[str, ...]] = {
    ("market", "daily_bar"): ("symbol", "trade_date", "adjust_type"),
    ("market", "adjustment_factor"): (
        "symbol",
        "trade_date",
        "adjust_type",
        "source_name",
        "version",
    ),
    ("raw", "daily_bar"): ("id",),
    ("factor", "factor_value"): (
        "symbol",
        "trade_date",
        "factor_name",
        "factor_version",
    ),
    ("raw", "corporate_action"): ("id",),
    ("fundamental", "financial_statement"): (
        "symbol",
        "statement_type",
        "period",
        "fiscal_year",
        "fiscal_period",
    ),
    ("raw", "financial_payload"): ("id",),
    ("research", "valuation_history"): ("symbol", "trade_date"),
}

# Schemas that live in the control-plane DuckDB file and must be delegated to
# the ATTACHed database.  We create local views for every table in these schemas
# so that ``schema.table`` references resolve without a ``ctrl.`` prefix.
CONTROL_SCHEMAS: tuple[str, ...] = (
    "market",
    "raw",
    "factor",
    "fundamental",
    "strategy",
    "portfolio",
    "risk",
    "trade",
    "lake",
    "metadata",
)

# Schemas for which we build parquet-backed warm views.  Other schemas are fully
# delegated to the control plane.
WARM_SCHEMAS: tuple[str, ...] = ("market", "raw", "factor", "fundamental")

# Upper bound for the ``base_release_tag`` chain walk.  Releases are a DAG in
# practice; the bound only protects against a malformed cycle.
_MAX_RELEASE_DEPTH = 16
_RELEASE_TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")


def checkpoint_hash(value: Any) -> str:
    data = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()


def partition_inventory(path: Path) -> list[tuple[str, int]]:
    """Identify every referenced partition, including those without a legacy manifest."""
    if registered := parquet_registry.inventory(path):
        return registered
    if files := shared_lake.logical_files(path):
        return sorted((name, size) for name, (size, _) in files.items())
    if lake_files.factor_layer(path):
        manifest = json.loads((path / "manifest.json").read_bytes())
        return sorted(("/".join(item["path"].replace("\\", "/").split("/")[3:]), item["size"])
                      for item in manifest["files"])
    return sorted(
        (file.relative_to(path).as_posix(), file.stat().st_size)
        for file in path.rglob("*.parquet")
    )


def _aligned_select(columns: list[str], glob_columns: list[str]) -> str:
    """Build a SELECT list aligned to ``columns`` for one parquet glob.

    Columns the glob does not carry are emitted as ``NULL AS <column>`` so
    that the ``UNION ALL`` of several release exports stays positionally
    aligned even when the exports disagree on their column set.
    """
    parts = []
    for column in columns:
        if column in glob_columns:
            parts.append(column)
        else:
            parts.append(f"NULL AS {column}")
    return ", ".join(parts)


def _raw_identity_guard(columns: list[str], control_rank: int) -> str:
    """Do not let ranking choose an arbitrary receipt for a reused raw id."""
    checks = [
        f"count(*) FILTER (__release_rank={control_rank}) OVER (PARTITION BY id)>1"
    ]
    for field in ("symbol", "trade_date", "source_name", "batch_id", "row_hash"):
        if field in columns:
            checks.append(
                f"min({field}) OVER (PARTITION BY id)<>max({field}) OVER (PARTITION BY id)"
            )
    return (
        "CASE WHEN id IS NOT NULL AND (" + " OR ".join(checks) + ") "
        "THEN error('ambiguous raw.daily_bar id: ' || id) ELSE true END"
    )


class WarmLayerStore:
    """Access exported Parquet warm layers as if they were local DuckDB tables."""

    def __init__(
        self,
        warm_root: str | Path | None = None,
        *,
        base_release_tag: str | None = None,
    ) -> None:
        self.warm_root = Path(warm_root or settings.warm_layer_root).resolve()
        # Optional parent release.  A release may only carry the tables it
        # actually changed (e.g. a factor backfill touching ``factor/
        # factor_value``); every other table resolves through this fallback.
        # Without it, every incremental write would have to copy ~700 MB of
        # Parquet just to publish ten new files.
        self.base_release_tag = base_release_tag

    def _exported_root(self) -> Path:
        return self.warm_root / "exported"

    @property
    def latest_release_tag(self) -> str | None:
        """Return the most recent *successful* release tag directory name.

        An interrupted or legacy failed export may leave a directory behind.
        Selecting it would make research read a partial release. Only releases
        whose summary reports ``all_ok=true`` are eligible.
        """
        exported = self._exported_root()
        if not exported.exists():
            return None
        candidates = [
            p.name
            for p in exported.iterdir()
            if p.is_dir() and (p / "export_summary.json").exists()
        ]
        if not candidates:
            return None
        successful = [tag for tag in candidates if self._release_is_complete(tag)]
        if not successful:
            return None
        # Tags are YYYYMMDD-HHMMSS; lexicographic sort == chronological sort.
        return sorted(successful)[-1]

    def _release_is_complete(self, release_tag: str) -> bool:
        """Return whether a release finished its export successfully.

        A missing or unreadable summary is treated as incomplete: an
        unverified release must never become the fact source.
        """
        summary = self.release_path(release_tag) / "export_summary.json"
        if not summary.exists():
            return False
        try:
            payload = json.loads(summary.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if not isinstance(payload, dict):
            return False
        return payload.get("all_ok") is True

    def release_path(self, release_tag: str | None = None) -> Path:
        """Return the path to a specific release (latest if not given)."""
        tag = release_tag or self.latest_release_tag
        if tag is None:
            raise ValueError(
                f"no warm-layer release found under {self._exported_root()}"
            )
        return self._exported_root() / tag

    def base_release_tag_for(self, release_tag: str) -> str | None:
        """Read the parent release recorded in a release's ``export_summary.json``.

        Partial releases (e.g. a factor backfill that only publishes
        ``factor/factor_value``) record their parent so readers automatically
        inherit every table and every date they did not publish.
        """
        summary = self.release_path(release_tag) / "export_summary.json"
        if not summary.exists():
            return None
        try:
            payload = json.loads(summary.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None
        if "checkpoint" in payload:
            # The recorded parent remains as provenance for tools walking the original
            # lineage. Readers resolve all physical layers directly at this boundary.
            self._validate_checkpoint(release_tag, payload)
            return None
        parent = payload.get("base_release_tag")
        return parent if isinstance(parent, str) and parent else None

    def _validate_checkpoint(self, tag: str, summary: dict) -> None:
        index = summary.get("checkpoint")
        if (
            not isinstance(index, dict)
            or summary.get("all_ok") is not True
            or summary.get("release_tag") != tag
            or index.get("version") != 1
            or index.get("source") != summary.get("base_release_tag")
            or checkpoint_hash(index) != summary.get("checkpoint_sha256")
            or not isinstance(index.get("sources"), dict)
            or not isinstance(index.get("source"), str)
            or index["source"] not in index["sources"]
            or not isinstance(index.get("tables"), dict)
            or set(index["tables"]) != {f"{s}.{t}" for s, t in WARM_TABLES}
        ):
            raise ValueError(f"invalid warm checkpoint: {tag}")
        for source, expected in index["sources"].items():
            if not _RELEASE_TAG.fullmatch(source) or source >= tag:
                raise ValueError(f"invalid checkpoint source: {source}")
            path = self.release_path(source) / "export_summary.json"
            if (
                not path.is_file()
                or path.resolve() != path
                or hashlib.sha256(path.read_bytes()).hexdigest() != expected
            ):
                raise ValueError(f"changed or missing checkpoint source: {source}")

    def release_dependencies(self, release_tag: str) -> list[str]:
        """All tags to retain. Shared file donors do not extend historical eligibility."""
        from app.database import (
            legacy_layers as old,
            market_history,
            raw_history,
            release_members,
            version_members as vm,
        )

        tags = self.release_sources(release_tag)
        data = self.warm_root.parent
        if ((data / "shared-v4c-transition.json").exists()
                or (data / ".retiring-v4c").exists()):
            market_history.receipt(data)
            inputs = {*market_history.SOURCES.values(), *raw_history.SOURCES.values()}
            for tag in sorted({key.split("/")[0] for key in inputs}):
                tags.extend(self.release_sources(tag))
        for tag in parquet_registry.retained(data):
            if tag == parquet_registry.FAILED:
                tags.append(tag)  # Quarantined evidence, never an input or a logical parent.
            else:
                tags.extend(self.release_sources(tag))
        if release_members.active(data):
            # Retain the complete sealed set even when a later snapshot supersedes a table.
            for tag in sorted({k.split("/")[0] for k in (
                *release_members.DONORS, *release_members.DONORS.values()
            )}):
                tags.extend(self.release_sources(tag))
        for key, donor in ((old.FACTOR, old.EXTENDED), (old.RAW, vm.RAW)):
            if key.split("/")[0] in tags and shared_lake.binding(self._exported_root() / key):
                tags.extend(self.release_sources(donor.split("/")[0]))
        return list(dict.fromkeys(tags))

    def release_sources(self, release_tag: str) -> list[str]:
        """Logical input releases, including checkpoint members, excluding physical donors."""
        lineage = self.release_lineage(release_tag)
        root = self.release_path(lineage[-1]) / "export_summary.json"
        summary = json.loads(root.read_text("utf-8"))
        return list(dict.fromkeys([*lineage, *summary.get("checkpoint", {}).get("sources", {})]))

    def table_mode_for(
        self, release_tag: str, schema: str, table: str
    ) -> str | None:
        """Return a table's release mode (``snapshot`` or ``delta``), if declared."""
        summary = self.release_path(release_tag) / "export_summary.json"
        if not summary.exists():
            return None
        try:
            payload = json.loads(summary.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        for item in payload.get("tables", []) if isinstance(payload, dict) else []:
            if (
                isinstance(item, dict)
                and item.get("schema") == schema
                and item.get("table") == table
            ):
                mode = item.get("mode")
                return mode if mode in {"snapshot", "delta"} else None
        return None

    def release_lineage(self, release_tag: str | None = None) -> list[str]:
        """Return the release chain starting at ``release_tag``.

        The chain follows ``base_release_tag`` links upwards: the requested
        release first, then its parent, then the grandparent, and so on.  A
        single-level fallback is not enough once releases are stacked (a
        factor backfill on top of a data release on top of the full release),
        because the middle release may not carry the table a reader needs.
        Invalid cycles and chains beyond the depth limit fail closed.
        """
        tag = release_tag or self.latest_release_tag
        if tag is None:
            return []
        chain: list[str] = []
        seen: set[str] = set()
        current: str | None = tag
        while current and current not in seen and len(chain) < _MAX_RELEASE_DEPTH:
            if not _RELEASE_TAG.fullmatch(current):
                raise ValueError(f"invalid warm release tag: {current}")
            parquet_registry.check_tag(self.warm_root.parent, current)
            if chain and not (self.release_path(current) / "export_summary.json").is_file():
                raise ValueError(f"missing warm release parent: {current}")
            seen.add(current)
            chain.append(current)
            current = self.base_release_tag_for(current)
        if current in seen:
            raise ValueError(f"warm release lineage contains a cycle: {tag}")
        if current:
            raise ValueError(
                f"warm release lineage exceeds {_MAX_RELEASE_DEPTH} levels: {tag}"
            )
        return chain

    def table_globs(
        self,
        schema: str,
        table: str,
        release_tag: str | None = None,
    ) -> list[Path]:
        """Return the glob paths for a warm table's parquet partitions.

        Tables absent from the requested release fall back to the parent
        release, so a release can carry only the tables it changed.  The whole
        ancestor chain is consulted, which keeps a table readable even when
        releases are stacked several levels deep.

        Only directories that actually exist are returned.  A table that is
        missing from the entire chain yields an empty list, and the caller
        skips it instead of pointing DuckDB at a non-existent path.
        """
        tag = release_tag or self.latest_release_tag
        if tag is None:
            raise ValueError(
                f"no warm-layer release found under {self._exported_root()}"
            )
        globs: list[Path] = []
        seen: set[Path] = set()
        # The lineage is ordered newest-first, and that order matters: the
        # release chain is not guaranteed to export the same column set (an
        # older release may still carry the surrogate ``id`` column that a
        # newer one dropped), so the *newest* release defines the view's
        # shape.  An explicitly configured base is therefore only appended
        # when the lineage does not already contain it; prepending it would
        # silently make an ancestor define the schema.
        candidates: list[str] = list(self.release_lineage(tag))
        if self.base_release_tag and self.base_release_tag not in candidates:
            candidates.append(self.base_release_tag)
        for candidate in candidates:
            if not candidate:
                continue
            summary = self.release_path(candidate) / "export_summary.json"
            if summary.is_file():
                payload = json.loads(summary.read_text("utf-8"))
                if "checkpoint" in payload:
                    self._validate_checkpoint(candidate, payload)
                    index = payload["checkpoint"]
                    layers = index["tables"].get(f"{schema}.{table}", [])
                    for layer in layers:
                        source = layer["tag"]
                        if source not in index["sources"]:
                            raise ValueError(f"untracked checkpoint source: {source}")
                        folder = self.release_path(source) / schema / table
                        if (
                            folder.resolve() != folder
                            or checkpoint_hash(partition_inventory(folder)) != layer["inventory"]
                        ):
                            raise ValueError(f"changed checkpoint partitions: {folder}")
                        if folder not in seen:
                            globs.append(folder)
                            seen.add(folder)
                    if layers and self.table_mode_for(
                        layers[-1]["tag"], schema, table
                    ) == "snapshot":
                        break
                    # Keep the legacy explicit fallback when no snapshot was reached.
                    continue
            path = self._exported_root() / candidate / schema / table
            parquet_registry.registered(path)
            if not path.is_dir():
                shared_lake.binding(path)  # Missing sealed folders cannot fall through to a parent.
            if (candidate == lake_files.TAG and (schema, table) == ("factor", "factor_value")
                    and summary.is_file() and not path.is_dir()
                    and any(item.get("table") == table for item in payload.get("tables", []))):
                raise ValueError("missing declared factor layer")
            if path.exists() and path not in seen:
                seen.add(path)
                globs.append(path)
                # A full snapshot supersedes the same table in every ancestor.
                # Delta releases intentionally continue walking the lineage.
                if self.table_mode_for(candidate, schema, table) == "snapshot":
                    break
        return globs

    def prices_qfq_glob(self) -> Path:
        """Return the glob path for the curated forward-adjusted price layer.

        During a publish, the old directory is briefly named ``.replacing-*``.
        A crash in that window must not make the sole materialization unreadable.
        """
        lake_root = Path(settings.data_lake_root).resolve()
        curated = lake_root / "curated"
        return lake_files.published_prices(curated / "prices_qfq")

    @parquet_registry.opening()
    def connect(
        self,
        control_db_path: str | Path | None = None,
        *,
        release_tag: str | None = None,
        read_only: bool = True,
        attach_control: bool = True,
    ) -> duckdb.DuckDBPyConnection:
        """Open a DuckDB connection backed by warm parquet (+ optional control plane).

        ``attach_control=False`` produces a pure Parquet connection that never
        opens the control-plane file.  That matters because DuckDB refuses to
        attach the same file twice once another connection holds it read-write
        ("Unique file handle conflict").  Research reads therefore run against
        Parquet only, while the few control-plane tables that are authoritative
        and not slimmed (``market.corporate_action``, ``market.trading_calendar``)
        are read through the ORM session that already owns the write handle.
        """
        control_db = Path(control_db_path or settings.metadata_db_path).resolve()
        if attach_control and not control_db.exists():
            raise FileNotFoundError(f"control-plane database not found: {control_db}")

        resolved_tag = self.release_path(release_tag).name
        con = duckdb.connect(":memory:")
        con.execute("SET threads = 1")

        # Attach the control-plane database READ_ONLY when present so this
        # connection can never write through the warm path.
        control_tables = set()
        if attach_control:
            attach_options = "(READ_ONLY)" if read_only else ""
            con.execute(f"ATTACH '{control_db}' AS ctrl {attach_options}")
            lake_files.validate_control(con, "ctrl")

        # Resolve which (schema, table) pairs this connection exposes.
        if attach_control:
            table_rows: list[tuple[str, str]] = []
            for schema in CONTROL_SCHEMAS:
                con.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
                rows = con.execute(
                    f"""
                    SELECT table_name
                    FROM information_schema.tables
                    WHERE table_catalog = 'ctrl'
                      AND table_schema = '{schema}'
                      AND (
                        (table_type = 'BASE TABLE' AND table_name NOT IN
                            ('factor_value_hot', 'security_status_event_hot',
                             'factor_run_refs', 'vendor_snapshot_refs', 'original_index',
                             'original_recipes', 'original_blocks', 'adjustment_factor_hot',
                             'daily_bar_hot', 'financial_payload_hot', 'valuation_snapshot_hot',
                             'financial_statement_hot',
                             'financial_indicator_hot', 'financial_statement_revision_hot'))
                        OR (table_schema, table_name) IN
                            (('factor', 'factor_value'), ('market', 'security_status_event'),
                             ('factor', 'factor_run'), ('raw', 'vendor_snapshot'),
                             ('metadata', 'json_body'), ('metadata', 'json_body_history'),
                             ('raw', 'daily_bar'), ('raw', 'financial_payload'),
                             ('market', 'daily_bar'), ('market', 'adjustment_factor'),
                             ('market', 'valuation_snapshot'),
                             ('fundamental', 'financial_statement'),
                             ('fundamental', 'financial_indicator'),
                             ('fundamental', 'financial_statement_revision'))
                      )
                    ORDER BY table_name
                    """
                ).fetchall()
                table_rows.extend((schema, row[0]) for row in rows)
            control_tables = set(table_rows)
            # Warm tables that do not exist in the control plane are still
            # exposed: a Parquet-only release (e.g. a research dataset) has no
            # control-plane counterpart, so enumerating the control catalog
            # alone would hide it from every attached caller.
            for schema, table_name in sorted(WARM_TABLES):
                if (schema, table_name) not in table_rows:
                    table_rows.append((schema, table_name))
        else:
            # Parquet-only mode: expose warm tables exclusively.  Control-plane
            # facts must be read through the caller's own handle.
            table_rows = sorted(WARM_TABLES)
            for schema in WARM_SCHEMAS:
                con.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")

        for schema, table_name in table_rows:
            con.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
            if (schema, table_name) not in WARM_TABLES:
                con.execute(
                    f"""
                    CREATE OR REPLACE VIEW {schema}.{table_name} AS
                    SELECT * FROM ctrl.{schema}.{table_name}
                    """
                )
                continue

            globs = self.table_globs(schema, table_name, resolved_tag)
            live = (
                release_tag is None
                and (schema, table_name) in _LIVE_KEYED_TABLES
                and (schema, table_name) in control_tables
            )
            if not globs:
                if live:
                    con.execute(
                        f"CREATE VIEW {schema}.{table_name} AS "
                        f"SELECT * FROM ctrl.{schema}.{table_name}"
                    )
                    if table_name == "adjustment_factor":
                        con.execute(
                            "CREATE VIEW market.archived_adjustment_factor AS "
                            "SELECT * FROM ctrl.market.adjustment_factor WHERE false"
                        )
                continue
            parquet_globs = [lake_files.layer_scan(g) for g in globs]
            # Parquet files include hive partition columns (trade_year,
            # trade_month) that the control-plane table does not have.  Build an
            # explicit column list so UNION ALL stays aligned.
            #
            # Releases in one chain do not necessarily export the same column
            # set: ``factor.factor_value`` was exported with a surrogate
            # ``id`` column before that column was dropped from the export.
            # Reusing the first glob's columns for every glob would make the
            # UNION ALL reference a column a later glob does not have, and
            # DuckDB raises ``Binder Error: Referenced column "id" not
            # found``.  Align every glob to the union of the column sets and
            # fill the columns it lacks with NULL.
            partition_cols = {"trade_year", "trade_month"}
            columns_by_glob: list[list[str]] = []
            for pattern in parquet_globs:
                col_rows = con.execute(
                    f"""
                    DESCRIBE
                    SELECT *
                    FROM {pattern}
                    """
                ).fetchall()
                columns_by_glob.append(
                    [c[0] for c in col_rows if c[0] not in partition_cols]
                )
            columns: list[str] = []
            for glob_columns in columns_by_glob:
                for column in glob_columns:
                    if column not in columns:
                        columns.append(column)
            if not columns:
                raise ValueError(
                    f"no columns found for warm table {schema}.{table_name}"
                )
            col_sql = ", ".join(columns)

            date_col = WARM_TABLE_DATE_COLUMNS[(schema, table_name)]
            parts = [
                f"SELECT {_aligned_select(columns, glob_columns)}, "
                f"{rank} AS __release_rank "
                f"FROM {pattern}"
                for rank, (pattern, glob_columns) in enumerate(
                    zip(parquet_globs, columns_by_glob, strict=True)
                )
            ]
            parquet_union = " UNION ALL ".join(parts)
            key_columns = WARM_TABLE_KEYS[(schema, table_name)]
            missing_keys = [key for key in key_columns if key not in columns]
            if missing_keys:
                raise ValueError(
                    f"warm table {schema}.{table_name} is missing key columns: "
                    f"{missing_keys}"
                )
            key_sql = ", ".join(key_columns)
            guard = "true"
            # Explicitly pinned readers must not acquire present-day backfills.
            # For the current dataset add the control rows to the same ranking
            # as the releases. Never reintroduce a superseded ancestor.
            if live:
                if table_name == "adjustment_factor":
                    # The seam needs two independent observations. The joined
                    # view could otherwise match a new control row to itself.
                    con.execute(f"""
                        CREATE VIEW market.archived_adjustment_factor AS
                        SELECT {col_sql} FROM ({parquet_union})
                        QUALIFY row_number() OVER (
                            PARTITION BY {key_sql} ORDER BY __release_rank
                        ) = 1
                    """)
                # Raw surrogate ids exist only for the linked subset of legacy
                # history. A NULL id cannot identify a control-plane backfill.
                where = ""
                if schema == "raw":
                    guard = _raw_identity_guard(columns, len(parquet_globs))
                    where = " WHERE id IS NOT NULL"
                parquet_union += (
                    f" UNION ALL SELECT {col_sql}, {len(parquet_globs)} AS __release_rank"
                    f" FROM ctrl.{schema}.{table_name}{where}"
                )
            # An absent raw ID is not an identity. Preserve all such receipts
            # without sorting millions of unrelated captures into one window.
            anonymous = ""
            identified = ""
            if (schema, table_name) == ("raw", "daily_bar"):
                sources = shared_lake.anonymous_sources(globs)
                original = " UNION ALL ".join(parts[i] for i in sources)
                anonymous = f"SELECT {col_sql} FROM ({original}) WHERE id IS NULL UNION ALL"
                identified = "WHERE id IS NOT NULL"
            parquet_selects = f"""
                {anonymous}
                SELECT {col_sql}
                FROM ({parquet_union}) {identified}
                QUALIFY {guard} AND row_number() OVER (
                    PARTITION BY {key_sql}
                    ORDER BY __release_rank
                ) = 1
            """
            if attach_control and not live:
                # A warm table may exist only in Parquet (a research dataset
                # has no control-plane counterpart).  Detect that case instead
                # of unioning against a table that does not exist.
                if (schema, table_name) not in control_tables:
                    con.execute(
                        f"""
                        CREATE OR REPLACE VIEW {schema}.{table_name} AS
                        {parquet_selects}
                        """
                    )
                    continue
                parquet_max = con.execute(
                    f"SELECT MAX({date_col}) FROM ({parquet_selects})"
                ).fetchone()[0]
                if parquet_max is not None:
                    con.execute(
                        f"""
                        CREATE OR REPLACE VIEW {schema}.{table_name} AS
                        {parquet_selects}
                        UNION ALL
                        SELECT {col_sql} FROM ctrl.{schema}.{table_name}
                        WHERE {date_col} > '{parquet_max}'
                        """
                    )
                    continue
                con.execute(
                    f"""
                    CREATE OR REPLACE VIEW {schema}.{table_name} AS
                    SELECT {col_sql} FROM ctrl.{schema}.{table_name}
                    """
                )
                continue

            con.execute(
                f"""
                CREATE OR REPLACE VIEW {schema}.{table_name} AS
                {parquet_selects}
                """
            )

        # Convenience view for the pre-computed forward-adjusted price layer.
        # This exists alongside ``market.daily_bar`` (which only stores
        # ``adjust_type='none'`` rows in the current design).
        prices_qfq = self.prices_qfq_glob()
        if prices_qfq.exists():
            price_paths = lake_files.sql_path(lake_files.qfq_files(prices_qfq))
            con.execute(
                f"""
                CREATE OR REPLACE VIEW market.prices_qfq AS
                SELECT *
                FROM read_parquet({price_paths}, hive_partitioning=true)
                """
            )

        return con

    def list_releases(self) -> list[dict[str, Any]]:
        """List available warm-layer releases with basic metadata."""
        exported = self._exported_root()
        if not exported.exists():
            return []
        releases: list[dict[str, Any]] = []
        for path in sorted(exported.iterdir()):
            summary = path / "export_summary.json"
            if not summary.exists():
                continue
            releases.append(
                {
                    "release_tag": path.name,
                    "path": str(path),
                    "summary_path": str(summary),
                }
            )
        return releases
