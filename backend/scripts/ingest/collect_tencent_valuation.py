"""End-to-end run of the Tencent valuation collection for one trading day."""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

from sqlalchemy.orm import Session

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.config.settings import settings  # noqa: E402
from app.services.tencent_valuation_collection import (  # noqa: E402
    TencentValuationCollectionService,
)
from app.utils.duckdb_write_lock import duckdb_write_lock  # noqa: E402


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    return date.fromisoformat(value)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Collect Tencent valuation observations into market.valuation_snapshot",
    )
    parser.add_argument("--trade-date", help="target trading date (YYYY-MM-DD)")
    parser.add_argument("--missing-only", action="store_true", help="skip existing Tencent rows")
    parser.add_argument("--db", help="override the control-plane database path")
    args = parser.parse_args()

    target = _parse_date(args.trade_date)
    db_path = Path(args.db or settings.metadata_db_path).resolve(strict=True)

    print("=== 腾讯估值采集 ===")
    print(f"目标交易日: {target or '最近已完整过去的交易日(由服务判定)'}")
    print("注意:")
    print("  1. 该源只能描述最近一个已完整过去的交易日，其他日期会被拒绝")
    print("     (规则: 严格早于当前北京自然日的最后交易日")
    print("      —— 21:00 跑采昨天，跨 0 点后才采新的一天)")
    print("  2. 取哪个价格字段由厂商行情日归属决定(09:15 滚动)，服务会实测校验")
    print("     ，不匹配则拒绝入库")
    print(f"数据库: {db_path}")

    with duckdb_write_lock(db_path.parent / "duckdb_write.lock"):
        if args.db:
            from sqlalchemy import create_engine

            bind = create_engine(f"duckdb:///{db_path.as_posix()}")
        else:
            from app.database.session import engine as bind

        try:
            with Session(bind) as db:
                result = TencentValuationCollectionService().run(
                    db, trade_date=target, missing_only=args.missing_only
                )
        finally:
            bind.dispose()
    print("\n=== 结果 ===")
    print(f"请求代码数     : {result.requested}")
    print(f"收到报价       : {result.received}")
    print(f"通过闸门       : {result.accepted}")
    print(f"拒绝           : {result.rejected}")
    print(f"入库行数       : {result.inserted}")
    print(f"取价字段       : {result.close_field}")
    if result.field_agreement:
        agreement = "  ".join(
            f"{key}={value:.2%}" for key, value in sorted(result.field_agreement.items())
        )
        print(f"字段一致率     : {agreement}")
    print(f"批次           : {result.batch_no} (id={result.batch_id})")
    if result.rejection_reasons:
        print(f"拒绝原因       : {result.rejection_reasons}")
    print("\n分所覆盖:")
    for exchange, counts in result.coverage_by_exchange.items():
        expected = counts.get("expected", 0)
        accepted = counts.get("accepted", 0)
        rate = accepted / expected if expected else 0.0
        print(f"  {exchange}: {accepted}/{expected} = {rate:.2%}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
