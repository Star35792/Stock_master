"""Curated analysis layer for the data lake.

The raw layer holds vendor dumps verbatim. The curated layer holds
analysis-ready datasets, every one aligned to the ``(symbol, trade_date)`` grid
so that every factor family reads the same shape. Two materializers live here:

- ``build_prices_qfq`` — forward-adjusted OHLCV computed *once* and written to
  ``curated/prices_qfq`` partitioned by year/month. This replaces the per-run
  QFQ recompute that every price-based factor used to pay for.
- ``build_fundamentals_pit`` — financial statements flattened from their JSON
  ``metrics`` blob into typed columns, keyed by ``report_date`` so factors can
  do a point-in-time ``ASOF JOIN ... report_date < trade_date`` without a JSON
  full-scan.

All timestamp handling stays UTC-agnostic: source dumps already land as DATE
columns in the raw layer, so no timezone conversion happens here.
"""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import sleep
from uuid import uuid4

import duckdb

from app.config.data_contracts import (
    PRODUCTION_ADJUSTMENT_FACTOR_SOURCE,
    PRODUCTION_ADJUSTMENT_FACTOR_VERSION,
)
from app.database.lake_binding import read_control
from app.lake.data_lake import DataLake, _compact_partitions
from app.lake.qfq import create_qfq_view
from app.lake.security_type import security_type_case_sql

logger = logging.getLogger(__name__)

# Line items pulled out of the raw ``metrics`` JSON into typed DECIMAL columns.
# Each column coalesces across the vendor's alias spellings, mirroring the alias
# tuples in app/services/financial_factors.py so the flattened table is a
# drop-in for the JSON lookups it replaces. Keyed by target statement_type.
_PIT_COLUMNS: dict[str, dict[str, tuple[str, ...]]] = {
    "balance": {
        "total_assets": ("total_assets", "total_asset", "assets_total"),
        "total_liabilities": ("total_liabilities", "total_liability", "liabilities_total"),
        "total_equity": (
            "total_equity",
            "total_shareholders_equity",
            "total_equity_attributable_to_parent",
            "shareholders_equity",
        ),
        "current_assets": ("current_assets", "total_current_assets"),
        "current_liabilities": ("current_liabilities", "total_current_liabilities"),
        "accounts_receivable": (
            "accounts_receivable",
            "notes_and_accounts_receivable",
            "receivable",
        ),
        "inventory": ("inventory", "inventories"),
    },
    "income": {
        "operating_income": ("operating_revenue", "total_revenue", "revenue", "operating_income"),
        "operating_cost": ("operating_cost", "operating_costs", "cost_of_revenue"),
        "operating_profit": ("operating_profit", "profit_from_operations"),
        "net_profit": (
            "net_profit",
            "net_income",
            "net_profit_attributable_to_parent",
            "parent_net_profit",
        ),
        "interest_expense": ("interest_expense", "finance_expense", "financial_expense"),
    },
    "cash_flow": {
        "operating_cash_flow": (
            "operating_cash_flow",
            "net_operating_cash_flow",
            "cash_flow_from_operations",
        ),
    },
}


@dataclass(frozen=True)
class CuratedDatasetResult:
    dataset: str
    path: str
    row_count: int
    min_date: str | None
    max_date: str | None
    created_at: str
    release_id: str | None = None
    checksum: str | None = None


@dataclass(frozen=True)
class PricesQfqPublishTransaction:
    result: CuratedDatasetResult
    staged_path: str
    retired_path: str | None


def _live_factors(
    con: duckdb.DuckDBPyConnection, source: str, version: str
) -> None:
    """Rebase the older prefix onto the current production factor at the seam.

    A new ex-date changes *every* earlier forward adjustment. Preserve the
    published ratios up to the first overlapping control date, then use the
    recalculated control series. Do not mutate any archived release.
    """
    con.execute(
        """
        CREATE OR REPLACE TEMP TABLE live_qfq AS
        WITH hot AS (
            SELECT symbol, trade_date, factor FROM ctrl.market.adjustment_factor
            WHERE adjust_type='qfq' AND source_name=$source AND version=$version
              AND quality_status='trusted'
        ), first_hot AS (
            SELECT symbol, min(trade_date) AS cut, first(factor ORDER BY trade_date) AS current_f
            FROM hot GROUP BY symbol
        ), archive AS (
            SELECT f.symbol, f.trade_date, f.factor, h.cut, h.current_f,
                max(f.factor) FILTER (WHERE f.trade_date=h.cut) OVER (
                    PARTITION BY f.symbol
                ) AS prior_f
            FROM market.archived_adjustment_factor f LEFT JOIN first_hot h USING(symbol)
            WHERE f.adjust_type='qfq' AND f.source_name=$source AND f.version=$version
              AND f.quality_status='trusted' AND (h.cut IS NULL OR f.trade_date<=h.cut)
        )
        SELECT symbol, trade_date, factor FROM hot
        UNION ALL
        SELECT symbol, trade_date,
            CASE WHEN cut IS NULL OR prior_f=current_f THEN factor
                 WHEN prior_f IS NULL OR prior_f<=0 OR current_f<=0
                    THEN error('invalid QFQ overlap for ' || symbol)
                 ELSE CAST((
                    (CAST(factor*10000000000 AS HUGEINT)*CAST(current_f*10000000000 AS HUGEINT)
                      + CAST(prior_f*10000000000 AS HUGEINT)//2)
                    // CAST(prior_f*10000000000 AS HUGEINT)
                 ) * 0.0000000001 AS DECIMAL(24,10)) END AS factor
        FROM archive WHERE cut IS NULL OR trade_date<cut
        """,
        {"source": source, "version": version},
    )


def verify_staged_prices(
    con: duckdb.DuckDBPyConnection, path: Path, *, source: str, version: str
) -> int:
    """Compare the actual staging files with control facts, independent of the warm views."""
    files = (path / "**/*.parquet").as_posix()
    # Audit keys across the entire release, not just the control window. Keep
    # the wide DECIMAL price columns out of this full-history hash join.
    missing_keys, extra_keys, invalid = con.execute(
        """
        WITH expected AS (
            SELECT symbol, trade_date FROM market.daily_bar
            WHERE adjust_type='none' AND quality_status='trusted'
                AND NOT coalesce(is_suspect,false)
        ), staged AS (
            SELECT symbol, trade_date, count(*) AS copies, count(qfq_factor) AS factors,
                   min(qfq_factor) AS min_factor
            FROM read_parquet($files, hive_partitioning=false)
            GROUP BY symbol, trade_date
        )
        SELECT count(*) FILTER (x.symbol IS NULL), count(*) FILTER (e.symbol IS NULL),
               count(*) FILTER (x.copies<>1 OR x.factors<>1 OR x.min_factor<=0)
        FROM expected e FULL JOIN staged x USING(symbol, trade_date)
        """,
        {"files": files},
    ).fetchone()
    if missing_keys or extra_keys or invalid:
        raise ValueError(
            f"staged QFQ key verification failed: missing={missing_keys}, extra={extra_keys}, "
            f"duplicate_or_invalid={invalid}"
        )
    checked, missing, unsafe, changed = con.execute(
        """
        WITH facts AS (
            SELECT d.*, a.factor, a.quality_status AS factor_status
            FROM ctrl.market.daily_bar d LEFT JOIN ctrl.market.adjustment_factor a
              ON a.symbol=d.symbol AND a.trade_date=d.trade_date AND a.adjust_type='qfq'
             AND a.source_name=$source AND a.version=$version
            WHERE d.adjust_type='none'
        ), compared AS (
            SELECT d.quality_status='trusted' AND NOT coalesce(d.is_suspect,false) AS eligible,
                x.symbol IS NOT NULL AS present,
                d.factor IS NULL OR d.factor<=0 OR d.factor_status IS DISTINCT FROM 'trusted'
                OR x.qfq_factor IS DISTINCT FROM d.factor
                OR x.security_type IS DISTINCT FROM d.security_type
                OR x.open IS DISTINCT FROM d.open*d.factor
                OR x.high IS DISTINCT FROM d.high*d.factor
                OR x.low IS DISTINCT FROM d.low*d.factor
                OR x.close IS DISTINCT FROM d.close*d.factor
                OR x.volume IS DISTINCT FROM d.volume
                OR x.amount IS DISTINCT FROM d.amount
                OR x.turnover_rate IS DISTINCT FROM d.turnover_rate AS differs
            FROM facts d LEFT JOIN read_parquet($files, hive_partitioning=false) x
            USING(symbol, trade_date)
        )
        SELECT count(*) FILTER (eligible), count(*) FILTER (eligible AND NOT present),
               count(*) FILTER (eligible IS NOT TRUE AND present),
               count(*) FILTER (eligible AND present AND differs)
        FROM compared
        """,
        {"files": files, "source": source, "version": version},
    ).fetchone()
    if not checked or missing or unsafe or changed:
        raise ValueError(
            f"staged QFQ verification failed: checked={checked}, missing={missing}, "
            f"unsafe={unsafe}, changed={changed}"
        )
    return checked


class CuratedLayer:
    """Builds analysis-ready datasets from the raw lake and vendor sources."""

    def __init__(self, lake: DataLake) -> None:
        self.lake = lake
        self.root = lake.root / "curated"

    def build_prices_qfq(self) -> CuratedDatasetResult:
        """Materialize forward-adjusted OHLCV from the latest file-lake raw bars.

        This is the offline-script path: it reads ``daily_bar`` and
        ``corporate_action`` releases from the local parquet lake. The QFQ series
        is expensive to derive, so it is computed once here rather than inside each
        factor run. Output is partitioned by year/month and sorted by
        (symbol, trade_date) to serve both per-symbol time series and
        per-date cross sections.

        Raises ``FileExistsError`` if ``curated/prices_qfq`` already exists; the
        caller must manage replacement for the offline path.
        """
        target = self.root / "prices_qfq"
        if target.exists():
            raise FileExistsError(f"curated dataset already exists, drop it first: {target}")
        daily = Path(self.lake.latest("daily_bar").path) / "**" / "*.parquet"
        actions = Path(self.lake.latest("corporate_action").path) / "**" / "*.parquet"
        target.mkdir(parents=True, exist_ok=False)

        connection = duckdb.connect()
        try:
            connection.execute("SET threads = 1")
            create_qfq_view(connection, daily_glob=str(daily), action_glob=str(actions))
            stats = _copy_prices_qfq(connection, target, turnover_rate_null=True)
        except Exception:
            _cleanup(target)
            raise
        finally:
            connection.close()
        _compact_partitions(target)
        return _result("prices_qfq", target, stats)

    def build_prices_qfq_from_db(
        self,
        db_path: str,
        *,
        daily_table: str = "market.daily_bar",
        trusted_filter: str = "quality_status = 'trusted' AND adjust_type = 'none'",
        factor_source_name: str = PRODUCTION_ADJUSTMENT_FACTOR_SOURCE,
        factor_version: str | None = PRODUCTION_ADJUSTMENT_FACTOR_VERSION,
        connection: duckdb.DuckDBPyConnection | None = None,
        publish: bool = True,
        live_control: bool = False,
    ) -> CuratedDatasetResult:
        """Materialize forward-adjusted OHLCV from live DuckDB tables.

        This is the ``daily_loop`` path: after ``AdjustmentBuildService`` has
        populated ``market.adjustment_factor`` with ``adjust_type='qfq'`` factors,
        the curated layer computes forward-adjusted prices on demand from
        ``adjust_type='none'`` rows and writes them to Parquet so
        ``CuratedDailyBarReader`` always serves current data.

        A dedicated DuckDB connection is opened to avoid polluting the ORM session,
        unless ``connection`` is supplied (e.g. a ``WarmLayerStore`` connection that
        merges parquet history with the control-plane hot window).

        The write is idempotent: it writes to a temporary directory. By default
        that directory atomically replaces ``curated/prices_qfq`` on success.
        Daily orchestration can pass ``publish=False`` to certify the staged
        dataset before making it visible to readers.
        """
        target = self.root / "prices_qfq"
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
        temp_target = self.root / f".prices_qfq.tmp-{stamp}-{uuid4().hex[:8]}"
        temp_target.mkdir(parents=True, exist_ok=False)

        qualified_filter = trusted_filter.replace("quality_status", "d.quality_status").replace(
            "adjust_type", "d.adjust_type"
        )
        factor_version_filter = "AND af.version = $factor_version" if factor_version else ""
        own_connection = connection is None
        try:
            connection = connection or read_control(db_path)
            connection.execute("SET threads = 1")
            factor_join = f"""
                JOIN LATERAL (
                    SELECT af.factor
                    FROM market.adjustment_factor af
                    WHERE af.symbol = d.symbol
                      AND af.trade_date = d.trade_date
                      AND af.adjust_type = 'qfq'
                      AND af.source_name = $factor_source_name
                      {factor_version_filter}
                    ORDER BY af.updated_at DESC, af.id DESC
                    LIMIT 1
                ) f ON true
            """
            params = {"factor_source_name": factor_source_name}
            if factor_version:
                params["factor_version"] = factor_version
            if live_control:
                if not factor_version or own_connection or publish:
                    raise ValueError("live QFQ requires a pinned version and staged warm build")
                _live_factors(connection, factor_source_name, factor_version)
                factor_join = "JOIN live_qfq f ON f.symbol=d.symbol AND f.trade_date=d.trade_date"
                params = {}
                qualified_filter += " AND NOT coalesce(d.is_suspect, false)"
            type_sql = "d.security_type" if live_control else security_type_case_sql("d.symbol")
            connection.execute(
                f"""
                COPY (
                    SELECT
                        d.symbol,
                        {type_sql} AS security_type,
                        d.trade_date,
                        d.open * f.factor AS open,
                        d.high * f.factor AS high,
                        d.low * f.factor AS low,
                        d.close * f.factor AS close,
                        d.volume, d.amount,
                        d.turnover_rate,
                        f.factor AS qfq_factor,
                        year(d.trade_date) AS year, month(d.trade_date) AS month
                    FROM {daily_table} d
                    {factor_join}
                    WHERE {qualified_filter}
                    ORDER BY d.symbol, d.trade_date
                ) TO $temp_target (
                    FORMAT PARQUET, COMPRESSION ZSTD,
                    PARTITION_BY (year, month), PER_THREAD_OUTPUT false,
                    ROW_GROUP_SIZE 100000
                )
                """,
                {
                    **params,
                    "temp_target": str(temp_target),
                },
            )
            stats = connection.execute(
                "SELECT count(*), min(trade_date), max(trade_date) FROM read_parquet(?)",
                [(temp_target / "**/*.parquet").as_posix()],
            ).fetchone()
            if live_control:
                verify_staged_prices(
                    connection, temp_target, source=factor_source_name, version=factor_version
                )
        except Exception:
            _cleanup(temp_target)
            raise
        finally:
            if own_connection and connection is not None:
                connection.close()

        # Skip compaction for the daily-loop path: it deletes many temporary
        # files and triggers bulk-delete guards in the execution environment.
        # read_parquet handles the per-thread output files fine.
        if own_connection:
            _compact_partitions(temp_target)
        if publish:
            _replace_directory(temp_target, target)
            result_path = target
        else:
            result_path = temp_target
        return _result("prices_qfq", result_path, stats)

    def publish_prices_qfq(self, staged: CuratedDatasetResult) -> CuratedDatasetResult:
        """Atomically publish a previously certified ``prices_qfq`` staging tree."""
        transaction = self.prepare_prices_qfq_publish(staged)
        self.finalize_prices_qfq_publish(transaction)
        return transaction.result

    def prepare_prices_qfq_publish(
        self, staged: CuratedDatasetResult
    ) -> PricesQfqPublishTransaction:
        """Swap in staged data while retaining the previous tree for rollback."""
        source = Path(staged.path).resolve()
        root = self.root.resolve()
        if source.parent != root or not source.name.startswith(".prices_qfq.tmp-"):
            raise ValueError(f"invalid prices_qfq staging path: {source}")
        if not source.exists():
            raise FileNotFoundError(f"prices_qfq staging path does not exist: {source}")
        target = self.root / "prices_qfq"
        retired = _replace_directory(source, target, retain_retired=True)
        result = CuratedDatasetResult(
            dataset=staged.dataset,
            path=str(target.resolve()),
            row_count=staged.row_count,
            min_date=staged.min_date,
            max_date=staged.max_date,
            created_at=staged.created_at,
            release_id=staged.release_id,
            checksum=staged.checksum,
        )
        return PricesQfqPublishTransaction(
            result=result,
            staged_path=str(source),
            retired_path=str(retired) if retired is not None else None,
        )

    def finalize_prices_qfq_publish(self, transaction: PricesQfqPublishTransaction) -> None:
        """Discard the retained tree only after release activation commits."""
        if transaction.retired_path is None:
            return
        try:
            _cleanup(Path(transaction.retired_path))
        except OSError:
            logger.warning(
                "Could not remove superseded curated directory: %s",
                transaction.retired_path,
                exc_info=True,
            )

    def rollback_prices_qfq_publish(self, transaction: PricesQfqPublishTransaction) -> None:
        """Restore the previous tree and keep the new tree staged for diagnosis."""
        target = self.root / "prices_qfq"
        staged = Path(transaction.staged_path)
        if staged.exists():
            raise FileExistsError(f"cannot roll back onto existing staging path: {staged}")
        if target.exists():
            _rename_directory(target, staged)
        if transaction.retired_path is not None:
            retired = Path(transaction.retired_path)
            if not retired.exists():
                raise FileNotFoundError(f"retained curated tree is missing: {retired}")
            _rename_directory(retired, target)

    def build_fundamentals_pit(self, source: str | Path) -> CuratedDatasetResult:
        """Flatten financial statements into typed, point-in-time columns.

        ``source`` is a Parquet file/glob with one row per
        (symbol, statement_type, period) carrying a JSON ``metrics`` blob and a
        ``report_date`` (disclosure date). Rows are pivoted so each symbol×period
        yields one wide row with every line item as a DECIMAL column, keyed by
        ``report_date`` for ASOF joins against the trade-date grid.
        """
        target = self.root / "fundamentals_pit"
        if target.exists():
            raise FileExistsError(f"curated dataset already exists, drop it first: {target}")
        source_glob = str(Path(source).resolve())
        target.mkdir(parents=True, exist_ok=False)

        connection = duckdb.connect()
        try:
            connection.execute("SET threads = 1")
            select_sql = _fundamentals_pit_select(source_glob)
            stats = connection.execute(
                f"SELECT count(*), min(report_date), max(report_date) FROM ({select_sql})"
            ).fetchone()
            connection.execute(
                f"""
                COPY (
                    SELECT *, year(report_date) AS year FROM ({select_sql})
                    ORDER BY symbol, report_date
                ) TO ? (
                    FORMAT PARQUET, COMPRESSION ZSTD,
                    PARTITION_BY (year), PER_THREAD_OUTPUT false,
                    ROW_GROUP_SIZE 100000
                )
                """,
                [str(target)],
            )
        except Exception:
            _cleanup(target)
            raise
        finally:
            connection.close()
        _compact_partitions(target)
        return _result("fundamentals_pit", target, stats)


def _fundamentals_pit_select(source_glob: str) -> str:
    """Build the SELECT that pivots JSON metrics into typed columns.

    Each target column is ``max(CASE WHEN statement_type = ...
    THEN metrics->>alias END)`` coalesced across aliases, grouped to one row per
    (symbol, report_date, period_end, fiscal_year, fiscal_period).
    """
    projections: list[str] = []
    for statement_type, columns in _PIT_COLUMNS.items():
        for column, aliases in columns.items():
            extracts = [
                f"try_cast(nullif(metrics->>'{alias}', '') AS DECIMAL(24,4))" for alias in aliases
            ]
            coalesced = f"coalesce({', '.join(extracts)})"
            projections.append(
                f"max(CASE WHEN statement_type = '{statement_type}' "
                f"THEN {coalesced} END) AS {column}"
            )
    projection_sql = ",\n            ".join(projections)
    literal = "'" + source_glob.replace("'", "''") + "'"
    return f"""
        SELECT
            symbol,
            report_date,
            period_end,
            fiscal_year,
            fiscal_period,
            {projection_sql}
        FROM read_parquet({literal}, hive_partitioning=true)
        GROUP BY symbol, report_date, period_end, fiscal_year, fiscal_period
    """


def _copy_prices_qfq(
    connection: duckdb.DuckDBPyConnection,
    target: Path,
    *,
    turnover_rate_null: bool,
) -> tuple:
    """Write the materialized prices_qfq parquet set and return (count, min, max)."""
    stats = connection.execute(
        "SELECT count(*), min(trade_date), max(trade_date) FROM qfq_bars"
    ).fetchone()
    turnover_expr = (
        "CAST(NULL AS DECIMAL(12,6)) AS turnover_rate" if turnover_rate_null else "turnover_rate"
    )
    connection.execute(
        f"""
        COPY (
            SELECT
                symbol,
                {security_type_case_sql("symbol")} AS security_type,
                trade_date,
                open_qfq AS open, high_qfq AS high,
                low_qfq AS low, close_qfq AS close,
                volume, amount,
                {turnover_expr},
                qfq_factor,
                year(trade_date) AS year, month(trade_date) AS month
            FROM qfq_bars
            ORDER BY symbol, trade_date
        ) TO ? (
            FORMAT PARQUET, COMPRESSION ZSTD,
            PARTITION_BY (year, month), PER_THREAD_OUTPUT false,
            ROW_GROUP_SIZE 100000
        )
        """,
        [str(target)],
    )
    return stats


def _replace_directory(source: Path, target: Path, *, retain_retired: bool = False) -> Path | None:
    """Publish a staged directory and discard the superseded materialization."""
    retired = target.parent / f".{target.name}.replacing-{uuid4().hex}"
    if target.exists():
        _rename_directory(target, retired)
    try:
        _rename_directory(source, target)
    except Exception:
        if retired.exists():
            _rename_directory(retired, target)
        raise
    if retain_retired:
        return retired if retired.exists() else None
    # This is a temporary swap companion, not a retained backup. If cleanup is
    # interrupted, the next maintenance pass can remove the orphaned directory.
    try:
        _cleanup(retired)
    except OSError:
        logger.warning("Could not remove superseded curated directory: %s", retired, exc_info=True)
    return None


def _rename_directory(source: Path, target: Path, *, attempts: int = 6) -> None:
    """Rename a directory with a short retry for transient Windows file locks."""
    for attempt in range(attempts):
        try:
            source.rename(target)
            return
        except PermissionError:
            if attempt + 1 >= attempts:
                raise
            sleep(0.05 * (attempt + 1))


def _cleanup(target: Path) -> None:
    if not target.exists():
        return
    shutil.rmtree(target)


def _result(dataset: str, target: Path, stats: tuple) -> CuratedDatasetResult:
    return CuratedDatasetResult(
        dataset=dataset,
        path=str(target.resolve()),
        row_count=int(stats[0]),
        min_date=stats[1].isoformat() if stats[1] else None,
        max_date=stats[2].isoformat() if stats[2] else None,
        created_at=datetime.now(UTC).isoformat(),
    )
