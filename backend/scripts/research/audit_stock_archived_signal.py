"""Challenge one November stock signal against its retained warm price vintages."""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from hashlib import file_digest, sha256
from pathlib import Path

import duckdb

from app.config.settings import settings
from app.database import lake_binding
from app.database.shared_lake import logical_files
from app.repositories.warm_layer import WARM_TABLE_KEYS, WarmLayerStore
from scripts.research.challenge_conditional_fill_paths import INITIAL_CASH
from scripts.research.freeze_stock_condition_candidates import (
    PICKS,
    SHANGHAI,
    _rank_signals,
    _sessions,
    _signal_pool,
)

ARCHIVES = ("20261111-0215-data-close", "20261111-0250-data-close")
EXECUTION = date(2026, 11, 11)
CUTOFF = datetime.combine(EXECUTION, time(9, 15), SHANGHAI)
SIGNAL = date(2026, 11, 10)
END_OF_DAY = datetime.combine(SIGNAL, time(15, 30), SHANGHAI)
PRICE_FIELDS = ("open", "high", "low", "close", "volume", "amount", "selected_raw_id")


@dataclass(frozen=True)
class _MappedMonths:
    folder: Path
    months: tuple[int, ...]


def _month(file: Path) -> int:
    if (len(file.parts) != 3 or ".." in file.parts
            or not file.parts[0].startswith("trade_year=")
            or not file.parts[1].startswith("trade_month=")
            or file.suffix != ".parquet"):
        raise ValueError(f"invalid daily partition in archive manifest: {file}")
    year, month = (int(part.split("=", 1)[1]) for part in file.parts[:2])
    period = date(year, month, 1)
    return period.year * 100 + period.month


type _Partitions = dict[str, list[list[str] | _MappedMonths]]


def _verify_price_partitions(
    store: WarmLayerStore, tag: str, sessions: tuple[date, ...], cutoff: datetime,
) -> tuple[_Partitions, str]:
    months = {day.year * 100 + day.month for day in sessions}
    hashes = []
    partitions = {}
    for schema in ("market", "raw"):
        directories = store.table_globs(schema, "daily_bar", tag)
        if not directories:
            raise ValueError(f"missing {schema}.daily_bar in {tag}")
        partitions[schema] = []
        for directory in directories:
            version = directory.parents[1].name
            if not store._release_is_complete(version):
                raise ValueError(f"incomplete archive {version}")
            manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
            stamp = datetime.fromisoformat(manifest["exported_at"])
            if ((manifest["schema"], manifest["table"], manifest["release_tag"])
                    != (schema, "daily_bar", version) or stamp.utcoffset() is None
                    or stamp >= cutoff):
                raise ValueError(f"identity or export clock mismatch in {version}/{schema}")
            found = {}
            shared = logical_files(directory)
            if shared is not None:
                expected = {Path(key) for key in shared if _month(Path(key)) in months}
            else:
                expected = {
                    path.relative_to(directory)
                    for period in months
                    for path in directory.glob(
                        f"trade_year={period // 100}/trade_month={period % 100}/*.parquet"
                    )
                }
            for item in manifest["files"]:
                relative = Path(item["path"].replace("\\", "/"))
                file = relative.relative_to(Path(version, schema, "daily_bar"))
                if _month(file) not in months:
                    continue
                path = directory / file
                if file in found or not path.resolve().is_relative_to(directory.resolve()):
                    raise ValueError(f"file identity or size mismatch: {path}")
                if shared is not None:
                    size, digest = shared.get(file.as_posix(), (None, None))
                else:
                    size = path.stat().st_size
                    with path.open("rb") as handle:
                        digest = file_digest(handle, "sha256").hexdigest()
                if size != item["size"] or digest != item["sha256"]:
                    raise ValueError(f"file checksum mismatch: {path}")
                found[file] = digest
                hashes.append((schema, len(partitions[schema]), relative.as_posix(), digest))
            if set(found) != expected:
                raise ValueError(f"manifest coverage differs from archive: {version}/{schema}")
            if found and shared is not None:
                checked = tuple(sorted({_month(file) for file in found}))
                partitions[schema].append(_MappedMonths(directory, checked))
            elif found:
                partitions[schema].append([str(directory / file) for file in sorted(found)])
        if not partitions[schema]:
            raise ValueError(f"no checked partitions for {schema}.daily_bar in {tag}")
    signature = sha256(json.dumps(sorted(hashes), separators=(",", ":")).encode()).hexdigest()
    return partitions, signature


def _mount_prices(db: duckdb.DuckDBPyConnection, partitions: _Partitions) -> None:
    for schema, release_groups in partitions.items():
        db.execute(f"CREATE SCHEMA {schema}")
        releases = []
        keys = ", ".join(WARM_TABLE_KEYS[schema, "daily_bar"])
        # An archived raw row without an ID cannot corroborate a selected raw reference.
        identifiable = " WHERE id IS NOT NULL" if schema == "raw" else ""
        for priority, paths in enumerate(release_groups):
            name = f"archive_{schema}_{priority}"
            if isinstance(paths, _MappedMonths):
                scan = lake_binding.layer_scan(paths.folder)
                months = ",".join(map(str, paths.months))
                db.execute(f"""
                    CREATE VIEW {name} AS SELECT * FROM {scan}
                    WHERE year(trade_date)*100 + month(trade_date) IN ({months})
                """)
            else:
                db.read_parquet(
                    paths, hive_partitioning=False, union_by_name=True
                ).create_view(name)
            duplicate = db.execute(f"""
                SELECT 1 FROM {name}{identifiable} GROUP BY {keys} HAVING count(*)>1 LIMIT 1
            """).fetchone()
            if duplicate:
                raise ValueError(f"ambiguous business key in {schema} archive priority {priority}")
            releases.append(f"SELECT *, {priority} AS archive_priority FROM {name}{identifiable}")
        union = " UNION ALL BY NAME ".join(releases)
        db.execute(f"""
            CREATE VIEW {schema}.daily_bar AS
            SELECT * EXCLUDE(archive_priority)
            FROM ({union})
            QUALIFY row_number() OVER (PARTITION BY {keys} ORDER BY archive_priority)=1
        """)


@dataclass(frozen=True)
class ArchivedSignal:
    end_rows: dict
    too_early: int
    after_close: int
    ordered_after_close: int
    complete_windows: int
    ordered_windows: int
    unverified_picks: str
    ranked_pool: int
    verified_picks: str
    partition_hash: str


def _read_archive(
    db: duckdb.DuckDBPyConnection, sessions: tuple[date, ...], signature: str,
) -> ArchivedSignal:
    prices = ", ".join(f"m.{field}" for field in PRICE_FIELDS)
    rows = db.execute(f"""
        SELECT m.symbol, {prices}, r.imported_at, m.created_at, m.updated_at
        FROM market.daily_bar m LEFT JOIN raw.daily_bar r
          ON r.id=m.selected_raw_id AND r.symbol=m.symbol AND r.trade_date=m.trade_date
          AND r.security_type=m.security_type AND r.adjust_type=m.adjust_type
          AND r.source_name=m.source_name
          AND r.open=m.open AND r.high=m.high AND r.low=m.low AND r.close=m.close
          AND r.volume=m.volume AND r.amount=m.amount
        WHERE m.trade_date=? AND m.security_type='stock' AND m.adjust_type='none'
          AND m.quality_status='trusted' AND m.is_suspect IS FALSE AND m.is_suspended IS FALSE
          AND m.created_at<=m.updated_at AND m.updated_at<?
    """, [SIGNAL, CUTOFF]).fetchall()
    end_rows = {symbol: tuple(row) for symbol, *row in rows}
    if len(end_rows) != len(rows):
        raise ValueError("ambiguous archived signal bars")
    visible = [(received, updated) for *_, received, _, updated in end_rows.values()
               if received is not None]
    after_close = [(received, updated) for received, updated in visible
                   if END_OF_DAY <= received < CUTOFF]
    signals, histories, _, _ = _signal_pool(db, sessions, CUTOFF)
    verified = {
        symbol for symbol, history in histories.items()
        if all(max(row[6], row[11]) <= row[5] and row[12] == row[13] for row in history)
    }
    broad, _, _ = _rank_signals(signals)
    ranked, _, _ = _rank_signals([entry for entry in signals if entry.symbol in verified])
    return ArchivedSignal(
        end_rows, sum(received < END_OF_DAY for received, _ in visible), len(after_close),
        sum(received <= updated for received, updated in after_close),
        len(histories), len(verified),
        "、".join(f"{x.symbol} {x.technical_limit:.2f}" for x in broad[:PICKS]) or "—",
        len(ranked),
        "、".join(f"{x.symbol} {x.technical_limit:.2f}" for x in ranked[:PICKS]) or "—",
        signature,
    )


def _read_both(store: WarmLayerStore, control: Path) -> list[ArchivedSignal]:
    with duckdb.connect(str(control), read_only=True) as db:
        sessions = _sessions(db, EXECUTION, CUTOFF - timedelta(microseconds=1))
    if sessions[-1] != SIGNAL:
        raise ValueError("archived signal date does not match the retained calendar")
    snapshots = []
    control_sql = control.as_posix().replace("'", "''")
    for tag in ARCHIVES:
        partitions, signature = _verify_price_partitions(store, tag, sessions, CUTOFF)
        with duckdb.connect(":memory:") as db:
            db.execute("SET TimeZone='UTC'")
            db.execute(f"ATTACH '{control_sql}' AS control (READ_ONLY)")
            _mount_prices(db, partitions)
            db.execute("""
                CREATE VIEW market.corporate_action AS SELECT * FROM control.market.corporate_action
            """)
            snapshots.append(_read_archive(db, sessions, signature))
        if (partitions, signature) != _verify_price_partitions(store, tag, sessions, CUTOFF):
            raise ValueError(f"archive changed while reading {tag}")
    return snapshots


def markdown(versions: list[ArchivedSignal]) -> str:
    table = [
        "| 信号日 | 日线归档 | 当日保留可信股票 | 15:30 前选定原始行 |"
        " 15:30 起选定原始行 | 其中顺序符合 | 21 日完整／顺序符合 | 合格排名股数 | 合格候选 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for tag, v in zip(ARCHIVES, versions, strict=True):
        table.append(f"| {SIGNAL} | {tag} | {len(v.end_rows)} | {v.too_early} | {v.after_close} |"
                     f" {v.ordered_after_close} | {v.complete_windows}／{v.ordered_windows} |"
                     f" {v.ranked_pool} | {v.verified_picks} |")
    table.extend(("", "| 日线归档 | 若省略血缘顺序检查的技术前四及价（仅用于反查） |",
                  "| --- | --- |"))
    table.extend(f"| {tag} | {v.unverified_picks} |"
                 for tag, v in zip(ARCHIVES, versions, strict=True))
    original, revised = (v.end_rows for v in versions)
    overlap = original.keys() & revised.keys()
    table.extend(("", "| 两归档共同证券 | 开盘变化 | 最高变化 | 最低变化 | 收盘变化 |"
                  " 成交量变化 | 成交额变化 | 选定原始行变化 |",
                  "|" + " ---: |" * (1 + len(PRICE_FIELDS))))
    diff_counts = [
        str(sum(original[symbol][i] != revised[symbol][i] for symbol in overlap))
        for i in range(len(PRICE_FIELDS))
    ]
    table.append(f"| {len(overlap)} | " + " | ".join(diff_counts) + " |")
    table.extend(("", "| 归档 | 所用月分区摘要 SHA-256 |", "| --- | --- |"))
    table.extend(f"| {tag} | `{v.partition_hash}` |"
                 for tag, v in zip(ARCHIVES, versions, strict=True))
    table.extend(("", "| 研究委托 | 成交 | 持仓 | 现金 |",
                  "| ---: | ---: | --- | ---: |", f"| 0 | 0 | 空仓 | {INITIAL_CASH:.2f} |"))
    return "\n".join(table)


def main() -> None:
    argparse.ArgumentParser(description=__doc__).parse_args()
    store = WarmLayerStore(warm_root=Path(settings.data_lake_root))
    print(markdown(_read_both(store, Path(settings.metadata_db_path).resolve(strict=True))))


if __name__ == "__main__":
    main()
