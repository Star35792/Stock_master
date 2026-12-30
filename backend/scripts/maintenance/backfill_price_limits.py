"""Restore missing stock price limits from the selected raw bar's reported values."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sqlalchemy import text  # noqa: E402

from app.config.settings import settings  # noqa: E402
from app.database import history_writes, market_history  # noqa: E402
from app.repositories.market.price_limit_evidence import (  # noqa: E402
    REPORTED_LIMITS_JOIN,
    TRUSTED_STOCK_BAR,
)
from app.utils.duckdb_write_lock import duckdb_write_lock  # noqa: E402

_INCOMPLETE = "(b.limit_up IS NULL OR b.limit_down IS NULL)"
_SCOPE = f"FROM market.daily_bar b WHERE {TRUSTED_STOCK_BAR} AND {_INCOMPLETE}"
_CANDIDATES = f"""
SELECT b.id, r.limit_up, r.limit_down
FROM market.daily_bar b
{REPORTED_LIMITS_JOIN}
WHERE {TRUSTED_STOCK_BAR} AND {_INCOMPLETE} AND r.id IS NOT NULL
  AND (b.limit_up IS NULL OR b.limit_up = r.limit_up)
  AND (b.limit_down IS NULL OR b.limit_down = r.limit_down)
ORDER BY b.id
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="只读统计候选，不写库")
    parser.add_argument("--batch-size", type=int, default=50_000)
    args = parser.parse_args(argv)
    if args.batch_size < 1:
        parser.error("--batch-size 必须大于 0")
    if args.dry_run:
        with duckdb.connect(settings.metadata_db_path, read_only=True) as db:
            missing = db.execute(f"SELECT count(*) {_SCOPE}").fetchone()[0]
            candidates = db.execute(f"SELECT count(*) FROM ({_CANDIDATES})").fetchone()[0]
        _print_preview(missing, candidates)
        return 0

    with duckdb_write_lock(timeout_seconds=120):
        return _run(args.batch_size)


def _print_preview(missing: int, candidates: int) -> None:
    print(f"缺一侧或双侧价带 {missing} 行；原始双边价带可恢复 {candidates} 行")
    print(f"保留缺失 {missing - candidates} 行")


def _run(batch_size: int) -> int:
    from app.database.session import SessionLocal
    from app.services.job_logging import logged_job

    with SessionLocal() as db:
        missing = db.scalar(text(f"SELECT count(*) {_SCOPE}"))
        updates = db.execute(text(_CANDIDATES)).all()
        _print_preview(missing, len(updates))
        if not updates:
            return 0
        with logged_job(db, job_name="restore_reported_price_limits", job_type="repair",
                        metadata={"policy": "selected_raw_reported_bands_only"}) as job:
            db.execute(text("""
                CREATE OR REPLACE TEMP TABLE _tmp_limits AS
                SELECT NULL::BIGINT AS id, NULL::DECIMAL(18,4) AS limit_up,
                       NULL::DECIMAL(18,4) AS limit_down
                WHERE 1=0
            """))
            for start in range(0, len(updates), batch_size):
                chunk = updates[start : start + batch_size]
                db.execute(
                    text("""
                        INSERT INTO _tmp_limits
                        SELECT unnest(:ids)::BIGINT, unnest(:ups)::DECIMAL(18,4),
                               unnest(:downs)::DECIMAL(18,4)
                    """),
                    {
                        "ids": [item[0] for item in chunk],
                        "ups": [item[1] for item in chunk],
                        "downs": [item[2] for item in chunk],
                    },
                )
            table = history_writes.native_target(
                db, market_history.DAILY, "b.id IN (SELECT id FROM _tmp_limits)"
            )
            updated = db.execute(text(f"""
                UPDATE {table} b
                SET limit_up=t.limit_up, limit_down=t.limit_down, updated_at=CURRENT_TIMESTAMP
                FROM _tmp_limits t WHERE b.id=t.id
                  AND (b.limit_up IS NULL OR b.limit_down IS NULL)
                  AND (b.limit_up IS NULL OR b.limit_up=t.limit_up)
                  AND (b.limit_down IS NULL OR b.limit_down=t.limit_down)
                RETURNING b.id
            """)).all()
            if len(updated) != len(updates):
                raise RuntimeError("price-limit candidates changed before repair")
            db.execute(text("DROP TABLE _tmp_limits"))
            job.rows_read = missing
            job.rows_updated = len(updated)
        print(f"已恢复 {len(updated)} 行供应商双边价带")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
