from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.database import market_history, raw_history, shared_lake
from app.database.vendor_projection import TAG
from app.lake.security_type import security_type_case_sql
from app.models.raw import ImportBatch, RawDailyBar


@dataclass(frozen=True)
class BulkDailyBarImportResult:
    input_count: int
    inserted_count: int
    skipped_count: int


@dataclass
class DailyBarContentIndex:
    hashes: set[tuple]
    legacy_values: set[tuple]


def _dump_target(connection):
    db, path = connection.execute("""
        SELECT database_name, path FROM duckdb_databases()
        WHERE database_name=current_database()
    """).fetchone()
    data = Path(path).absolute().parent if path else None
    if market_history.installed(connection, db) or data is not None:
        if market_history.validate(connection, db, data):
            return raw_history.DAILY + "_hot"
    return raw_history.DAILY


def _prior_dump_rows(connection, source: str, first: date | None) -> str:
    """Include sealed raw observations, even those whose old surrogate ID is NULL."""
    if source != "hithink_finance_dump" or first is None:
        return "raw.daily_bar"
    database = connection.execute(
        "SELECT path FROM duckdb_databases() WHERE database_name=current_database()"
    ).fetchone()
    if not database or not database[0]:
        return "raw.daily_bar"
    path = Path(database[0]).resolve()
    if path != Path(settings.metadata_db_path).resolve():
        return "raw.daily_bar"
    folder = path.parent / "warm" / "exported" / TAG / "raw/daily_bar"
    bound = shared_lake.binding(folder)
    if bound is None:
        return "raw.daily_bar"
    from app.database.lake_binding import layer_scan
    from app.repositories.warm_layer import WarmLayerStore
    from app.repositories.warm_verification import verified_layers

    # Consult every currently published raw delta, including observations that
    # have since aged out of the control window. Never use a failed export.
    store = WarmLayerStore(path.parent / "warm")
    scopes = ["raw.daily_bar"]
    if first <= date(2026, 10, 26):
        scopes.append(bound[1])
    if tag := store.latest_release_tag:
        for layer in verified_layers(connection, store, tag, "raw", "daily_bar"):
            if layer != folder:
                scopes.append(layer_scan(layer))
    if len(scopes) == 1:
        return scopes[0]
    columns = ("source_name, symbol, trade_date, adjust_type, security_type, row_hash, "
               "open, high, low, close, volume, amount")
    return "(" + " UNION ALL ".join(f"SELECT {columns} FROM {s}" for s in scopes) + ")"


def _windows(first: date, last: date) -> list[tuple[str, str]]:
    """Bound the JSON DISTINCT and history hash join to one quarter at a time."""
    periods = []
    while first <= last:
        end = min(first + timedelta(days=89), last)
        lower = (first - date(1970, 1, 1)).days * 86_400_000 - 28_800_000
        upper = (end - date(1970, 1, 1)).days * 86_400_000 + 57_600_000
        periods.append((
            f"AND date_ms >= {lower} AND date_ms < {upper}",
            f"AND r.trade_date BETWEEN DATE '{first}' AND DATE '{end}'",
        ))
        first = end + timedelta(days=1)
    return periods


class RawDailyBarImportRepository:
    def create_batch(
        self,
        db: Session,
        *,
        batch_no: str,
        source_name: str,
        source_type: str,
        dataset: str,
        request_params: dict,
        file_path: str | None = None,
    ) -> ImportBatch:
        batch = ImportBatch(
            batch_no=batch_no,
            source_name=source_name,
            source_type=source_type,
            dataset=dataset,
            file_path=file_path,
            request_params=request_params,
            status="running",
        )
        db.add(batch)
        db.flush()
        return batch

    def add_daily_bar(self, db: Session, row: RawDailyBar) -> None:
        db.add(row)

    def add_daily_bar_if_changed(self, db: Session, row: RawDailyBar) -> bool:
        filters = [
            RawDailyBar.source_name == row.source_name,
            RawDailyBar.symbol == row.symbol,
            RawDailyBar.trade_date == row.trade_date,
            RawDailyBar.adjust_type == row.adjust_type,
            RawDailyBar.security_type == row.security_type,
        ]
        for field_name in ("open", "high", "low", "close", "volume", "amount"):
            column = getattr(RawDailyBar, field_name)
            value = getattr(row, field_name)
            filters.append(column.is_(None) if value is None else column == value)
        if db.scalar(select(RawDailyBar.id).where(*filters).limit(1)) is not None:
            return False
        db.add(row)
        return True

    def load_daily_bar_content_index(
        self,
        db: Session,
        *,
        source_name: str,
        start_date: date,
        end_date: date,
        adjust_type: str,
    ) -> DailyBarContentIndex:
        """Read the requested source/window once before a repeated sync."""
        columns = (
            RawDailyBar.source_name,
            RawDailyBar.symbol,
            RawDailyBar.trade_date,
            RawDailyBar.adjust_type,
            RawDailyBar.security_type,
            RawDailyBar.row_hash,
            RawDailyBar.open,
            RawDailyBar.high,
            RawDailyBar.low,
            RawDailyBar.close,
            RawDailyBar.volume,
            RawDailyBar.amount,
        )
        existing = db.execute(
            select(*columns).distinct().where(
                RawDailyBar.source_name == source_name,
                RawDailyBar.adjust_type == adjust_type,
                RawDailyBar.trade_date >= start_date,
                RawDailyBar.trade_date <= end_date,
            )
        ).all()
        hashes: set[tuple] = set()
        legacy_values: set[tuple] = set()
        for record in existing:
            key = tuple(record[:5])
            if record[5]:
                hashes.add((*key, record[5]))
            else:
                legacy_values.add((*key, *record[6:]))

        return DailyBarContentIndex(hashes=hashes, legacy_values=legacy_values)

    def add_daily_bars_if_changed(
        self,
        db: Session,
        rows: list[RawDailyBar],
        *,
        content_index: DailyBarContentIndex,
    ) -> int:
        """Insert distinct content versions without a query per vendor row."""
        pending: list[RawDailyBar] = []
        for row in rows:
            key = (
                row.source_name, row.symbol, row.trade_date,
                row.adjust_type, row.security_type,
            )
            content_hash = (*key, row.row_hash)
            values = (
                *key, row.open, row.high, row.low, row.close,
                row.volume, row.amount,
            )
            if (
                (row.row_hash and content_hash in content_index.hashes)
                or values in content_index.legacy_values
            ):
                continue
            pending.append(row)
            if row.row_hash:
                content_index.hashes.add(content_hash)
            else:
                content_index.legacy_values.add(values)
        db.add_all(pending)
        return len(pending)

    def bulk_import_hithink_daily_dump(
        self,
        connection,
        *,
        batch_id: int,
        source_name: str,
        source_type: str,
        path: str | Path,
    ) -> BulkDailyBarImportResult:
        """Insert new HiThink dump content versions without duplicating identical rows."""
        input_count, dated, first, last = connection.execute(
            "SELECT count(*),count(date_ms),epoch_ms(min(date_ms)+28800000)::DATE,"
            "epoch_ms(max(date_ms)+28800000)::DATE FROM read_parquet(?) WHERE adjusted = 'none'",
            [str(path)],
        ).fetchone()
        if input_count != dated:
            raise ValueError("HiThink dump contains a missing session date")
        if not input_count:
            return BulkDailyBarImportResult(0, 0, 0)
        target = _dump_target(connection)
        prior = _prior_dump_rows(connection, source_name, first)
        periods = _windows(first, last) if prior != "raw.daily_bar" else [("", "")]
        # Validate all slices before writing any of them, including for direct callers.
        conflict_count = sum(
            connection.execute(
                f"""
                SELECT count(*)
                FROM (
                    SELECT upper(thscode), epoch_ms(date_ms + 28800000)::DATE
                    FROM read_parquet(?)
                    WHERE adjusted = 'none' {source_dates}
                    GROUP BY 1, 2
                    HAVING count(DISTINCT sha256(CAST(json_object(
                        'thscode', thscode,
                        'currency', currency,
                        'interval', interval,
                        'adjusted', adjusted,
                        'date_ms', date_ms,
                        'open_price', open_price,
                        'high_price', high_price,
                        'low_price', low_price,
                        'close_price', close_price,
                        'volume', volume,
                        'turnover', turnover
                    ) AS VARCHAR))) > 1
                ) conflicts
                """,
                [str(path)],
            ).fetchone()[0]
            for source_dates, _ in periods
        )
        if conflict_count:
            raise ValueError(
                f"HiThink daily dump contains {conflict_count} conflicting business keys"
            )

        symbol_expr = "upper(thscode)"
        columns = """
            batch_id, source_name, source_type, source_priority,
            symbol, raw_symbol, security_type, trade_date, adjust_type,
            open, high, low, close, volume, amount, raw_payload, row_hash
        """
        if target != raw_history.DAILY:
            # The importer's transaction must conflict with concurrent changes
            # to a referenced body, just like individual ORM writes.
            epoch = connection.execute(f"""
                UPDATE {raw_history.WRITERS} SET epoch=epoch+1
                WHERE relation_name='{raw_history.DAILY}' RETURNING epoch
            """).fetchone()
            if not epoch:
                raise ValueError("missing raw write guard")
            columns = "id, " + columns
        for source_dates, archive_dates in periods:
            rows = f"""
            WITH normalized AS (
                SELECT
                    {symbol_expr} AS symbol,
                    {security_type_case_sql(symbol_expr)} AS security_type,
                    epoch_ms(date_ms + 28800000)::DATE AS trade_date,
                    CAST(open_price AS DECIMAL(18, 4)) AS open,
                    CAST(high_price AS DECIMAL(18, 4)) AS high,
                    CAST(low_price AS DECIMAL(18, 4)) AS low,
                    CAST(close_price AS DECIMAL(18, 4)) AS close,
                    CAST(volume AS DECIMAL(24, 4)) AS volume,
                    CAST(turnover AS DECIMAL(24, 4)) AS amount,
                    json_object(
                        'thscode', thscode,
                        'currency', currency,
                        'interval', interval,
                        'adjusted', adjusted,
                        'date_ms', date_ms,
                        'open_price', open_price,
                        'high_price', high_price,
                        'low_price', low_price,
                        'close_price', close_price,
                        'volume', volume,
                        'turnover', turnover
                    ) AS raw_payload
                FROM read_parquet(?)
                WHERE adjusted = 'none' {source_dates}
            ), content_versions AS (
                SELECT DISTINCT *, sha256(raw_payload) AS row_hash
                FROM normalized
            )
            SELECT
                ?, ?, ?, 40,
                d.symbol, d.symbol, d.security_type, d.trade_date, 'none',
                d.open, d.high, d.low, d.close, d.volume, d.amount,
                d.raw_payload, d.row_hash
            FROM content_versions d
            WHERE NOT EXISTS (
                SELECT 1
                FROM {prior} r
                WHERE r.source_name = ?
                  AND r.symbol = d.symbol
                  AND r.trade_date = d.trade_date
                  {archive_dates}
                  AND r.adjust_type = 'none'
                  AND (
                      r.row_hash = d.row_hash
                      OR (
                          r.row_hash IS NULL
                          AND r.security_type = d.security_type
                          AND r.open IS NOT DISTINCT FROM d.open
                          AND r.high IS NOT DISTINCT FROM d.high
                          AND r.low IS NOT DISTINCT FROM d.low
                          AND r.close IS NOT DISTINCT FROM d.close
                          AND r.volume IS NOT DISTINCT FROM d.volume
                          AND r.amount IS NOT DISTINCT FROM d.amount
                      )
                  )
            )
            """
            if target != raw_history.DAILY:
                # Explicit IDs do not advance a sequence. Check them in the
                # same statement, including IDs now held by receipts only.
                rows = f"""
                    WITH numbered AS MATERIALIZED (
                        SELECT nextval('raw_daily_bar_id_seq') AS generated_id, * FROM ({rows})
                    )
                    SELECT CASE WHEN r.id IS NOT NULL THEN error('conflicting historical receipt')
                                ELSE n.generated_id END, n.* EXCLUDE (generated_id)
                    FROM numbered n LEFT JOIN {raw_history.RECEIPTS} r
                      ON r.relation_name='{raw_history.DAILY}' AND r.id=n.generated_id
                    ORDER BY n.generated_id
                """
            connection.execute(
                f"INSERT INTO {target} ({columns}) {rows}",
                [str(path), batch_id, source_name, source_type, source_name],
            )
        inserted_count = int(
            connection.execute(
                "SELECT count(*) FROM raw.daily_bar WHERE batch_id = ?",
                [batch_id],
            ).fetchone()[0]
        )
        return BulkDailyBarImportResult(
            input_count=input_count,
            inserted_count=inserted_count,
            skipped_count=input_count - inserted_count,
        )

    def finish_batch(
        self,
        db: Session,
        batch: ImportBatch,
        *,
        status: str,
        row_count: int,
        accepted_count: int,
        rejected_count: int,
        error_message: str | None = None,
    ) -> None:
        batch.status = status
        batch.row_count = row_count
        batch.accepted_count = accepted_count
        batch.rejected_count = rejected_count
        batch.error_message = error_message
        batch.finished_at = db.scalar(select(func.now()))
