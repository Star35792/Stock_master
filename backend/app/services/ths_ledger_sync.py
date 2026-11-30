"""同花顺投资账本 → 本机持仓账本的同步服务。

权威口径（2026-11-30 实测）：

- ``queryMoneyHistory`` 的资金流水重放出的持仓，与 ``queryDayProfitSummary``
  的标的集合完全吻合，因此**流水重放是权威口径**；
- ``queryStockPosition`` 同期返回空持仓，只写进 ``position_source_snapshot``
  做交叉校验，绝不覆盖重放结果。

写入策略：全部流水幂等写进一个**由同步托管**的账本（``external_key`` 固定为
``ths_ledger``）。账本按 ``(模拟键)`` 去重，重复同步不会产生重复流水。原始响应
先落 ``raw.import_batch`` + ``raw.vendor_snapshot`` 留痕，再归一化入账。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.data_sources.mcp_client import OAuthTokenStore
from app.data_sources.ths_ledger import (
    SOURCE_NAME,
    SOURCE_TYPE,
    ThsLedgerAccount,
    ThsLedgerAccountSnapshot,
    ThsLedgerDataSource,
    ThsLedgerMoneyHistory,
    ThsLedgerTrade,
)
from app.models.positions import (
    MANUAL_SOURCE,
    PositionBook,
    PositionSourceSnapshot,
    PositionTrade,
)
from app.models.raw import RawVendorSnapshot
from app.repositories.positions import (
    PositionBookRepository,
    PositionSourceSnapshotRepository,
)
from app.repositories.raw import RawDailyBarImportRepository, RawVendorSnapshotRepository
from app.services.job_logging import logged_job
from app.services.position_book import from_quants, replay_ledger

JOB_NAME = "ths_ledger_sync"
DATASET_TRADES = "money_history"
DATASET_POSITIONS = "stock_position"
MANAGED_BOOK_NAME = "同花顺投资账本"
SHANGHAI = ZoneInfo("Asia/Shanghai")


class ThsLedgerSyncError(RuntimeError):
    """同步无法继续（无账户、账本冲突等）。"""


class ThsLedgerNotAuthorized(ThsLedgerSyncError):
    """本地没有可用令牌；属于「还没授权」，不是同步失败。"""


@dataclass
class ThsLedgerSyncResult:
    book_id: int
    book_name: str
    book_adopted: bool = False
    accounts: int = 0
    trades_fetched: int = 0
    trades_inserted: int = 0
    trades_duplicated: int = 0
    ignored_ops: dict[str, int] = field(default_factory=dict)
    snapshot_status: dict[str, str] = field(default_factory=dict)
    snapshot_rows: int = 0
    cash: Decimal = Decimal()
    replayed_positions: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    job_status: str = "success"

    def as_metadata(self) -> dict:
        return {
            "book_id": self.book_id,
            "book_name": self.book_name,
            "book_adopted": self.book_adopted,
            "accounts": self.accounts,
            "trades_fetched": self.trades_fetched,
            "trades_inserted": self.trades_inserted,
            "trades_duplicated": self.trades_duplicated,
            "ignored_ops": self.ignored_ops,
            "snapshot_status": self.snapshot_status,
            "snapshot_rows": self.snapshot_rows,
            "cash": str(self.cash),
            "replayed_positions": self.replayed_positions,
            "warnings": self.warnings,
        }


class ThsLedgerSyncService:
    def __init__(
        self,
        *,
        data_source: ThsLedgerDataSource | None = None,
        book_repository: PositionBookRepository | None = None,
        snapshot_repository: PositionSourceSnapshotRepository | None = None,
        import_repository: RawDailyBarImportRepository | None = None,
        vendor_snapshot_repository: RawVendorSnapshotRepository | None = None,
    ) -> None:
        self.data_source = data_source or ThsLedgerDataSource()
        self.book_repository = book_repository or PositionBookRepository()
        self.snapshot_repository = (
            snapshot_repository or PositionSourceSnapshotRepository()
        )
        self.import_repository = import_repository or RawDailyBarImportRepository()
        self.vendor_snapshot_repository = (
            vendor_snapshot_repository or RawVendorSnapshotRepository()
        )

    # ------------------------------------------------------------------
    # 账本解析
    # ------------------------------------------------------------------
    def resolve_book(
        self, positions_db: Session, *, book_id: int | None = None
    ) -> tuple[PositionBook, bool]:
        """找到（或建立）同步托管账本。

        显式指定 ``book_id`` 时先做绑定校验：只允许绑定空的手工账本或已经由
        本来源托管的账本，绝不覆盖已有的手工流水。

        未指定时优先用 ``external_key`` 绑定的账本；若本机只有一个空的手工账本，
        就把它升级成托管账本（避免凭空多出一本空账本）；否则新建。
        """

        if book_id is not None:
            book = self.book_repository.get_book(positions_db, book_id=book_id)
            if book is None:
                raise ThsLedgerSyncError(f"持仓账本不存在：{book_id}")
            if book.external_key not in (None, SOURCE_NAME):
                raise ThsLedgerSyncError(
                    f"账本 {book.name} 已绑定其它来源 {book.external_key}，拒绝覆盖"
                )
            if book.source_name == MANUAL_SOURCE and self.book_repository.count_trades(
                positions_db, book_id=book.id
            ) > 0:
                raise ThsLedgerSyncError(
                    f"账本 {book.name} 已有手工流水，同步不会覆盖它；请另建账本再同步"
                )
            adopted = book.external_key is None
            book.source_name = SOURCE_NAME
            book.external_key = SOURCE_NAME
            note = book.note or ""
            marker = "由同花顺投资账本同步托管"
            if marker not in note:
                book.note = (note + "；" if note else "") + marker
            self.book_repository.save_book(positions_db, book=book)
            return book, adopted

        book = self.book_repository.get_book_by_external_key(
            positions_db, external_key=SOURCE_NAME
        )
        if book is not None:
            return book, False

        books = self.book_repository.list_books(positions_db)
        if len(books) == 1:
            candidate = books[0]
            if self.book_repository.count_trades(
                positions_db, book_id=candidate.id
            ) == 0 and candidate.source_name == MANUAL_SOURCE:
                candidate.source_name = SOURCE_NAME
                candidate.external_key = SOURCE_NAME
                note = candidate.note or ""
                marker = "由同花顺投资账本同步托管"
                if marker not in note:
                    candidate.note = (note + "；" if note else "") + marker
                self.book_repository.save_book(positions_db, book=candidate)
                return candidate, True

        existing = self.book_repository.get_book_by_name(
            positions_db, name=MANAGED_BOOK_NAME
        )
        if existing is not None:
            existing.source_name = SOURCE_NAME
            existing.external_key = SOURCE_NAME
            self.book_repository.save_book(positions_db, book=existing)
            return existing, False

        created = PositionBook(
            name=MANAGED_BOOK_NAME,
            cash_quants=0,
            note="由同花顺投资账本同步托管；流水与现金以来源账本为准",
            source_name=SOURCE_NAME,
            external_key=SOURCE_NAME,
        )
        self.book_repository.save_book(positions_db, book=created)
        return created, True

    # ------------------------------------------------------------------
    # 同步
    # ------------------------------------------------------------------
    def sync(
        self,
        duckdb_db: Session,
        positions_db: Session,
        *,
        trade_date: date | None = None,
        start_date: date | None = None,
        book_id: int | None = None,
    ) -> ThsLedgerSyncResult:
        today = trade_date or datetime.now(SHANGHAI).date()
        window_start = start_date or date.fromisoformat(settings.ths_ledger_history_start)

        if OAuthTokenStore(settings.ths_ledger_token_path).load() is None:
            raise ThsLedgerNotAuthorized(
                "本地没有同花顺账本令牌；请先在 backend/ 下执行 "
                "`python -m scripts.ingest.ths_ledger_auth` 完成一次交互授权"
            )

        book, adopted = self.resolve_book(positions_db, book_id=book_id)
        result = ThsLedgerSyncResult(
            book_id=book.id, book_name=book.name, book_adopted=adopted
        )

        accounts = self.data_source.list_accounts()
        if not accounts:
            raise ThsLedgerSyncError("同花顺账本没有返回任何账户，无法同步")
        result.accounts = len(accounts)

        with logged_job(
            duckdb_db,
            job_name=JOB_NAME,
            job_type="import",
            metadata={
                "source_name": SOURCE_NAME,
                "book_id": book.id,
                "window": [window_start.isoformat(), today.isoformat()],
            },
        ) as job:
            batch_no = f"ths-ledger-{today:%Y%m%d}-{uuid.uuid4().hex[:8]}"
            batch = self.import_repository.create_batch(
                duckdb_db,
                batch_no=batch_no,
                source_name=SOURCE_NAME,
                source_type=SOURCE_TYPE,
                dataset=DATASET_TRADES,
                request_params={
                    "accounts": [account.account_id for account in accounts],
                    "start_date": window_start.isoformat(),
                    "end_date": today.isoformat(),
                },
            )

            histories = self._fetch_histories(accounts, window_start, today, result)
            self._retain_raw(duckdb_db, batch.id, accounts, histories, today, result)
            self._write_trades(positions_db, book, histories, result)

            snapshots = self.data_source.fetch_position_snapshot(accounts)
            self._retain_position_raw(duckdb_db, batch.id, snapshots, today, result)
            self._write_snapshots(positions_db, book, snapshots, today, result)

            self._update_cash(positions_db, book, snapshots, result)
            book.last_synced_at = datetime.now(SHANGHAI)
            self.book_repository.save_book(positions_db, book=book)

            self._verify(positions_db, book, accounts, today, result)

            self.import_repository.finish_batch(
                duckdb_db,
                batch,
                status="success" if not result.warnings else "partial",
                row_count=result.trades_fetched + result.snapshot_rows,
                accepted_count=result.trades_inserted,
                rejected_count=result.trades_duplicated,
                error_message="; ".join(result.warnings) or None,
            )
            job.rows_read = result.trades_fetched
            job.rows_inserted = result.trades_inserted
            job.rows_failed = result.trades_duplicated
            job.status = "success" if not result.warnings else "partial"
            job.metadata_ = {**(job.metadata_ or {}), **result.as_metadata()}
            result.job_status = job.status

        positions_db.commit()
        return result

    # ------------------------------------------------------------------
    # 内部步骤
    # ------------------------------------------------------------------
    def _fetch_histories(
        self,
        accounts: list[ThsLedgerAccount],
        window_start: date,
        today: date,
        result: ThsLedgerSyncResult,
    ) -> list[ThsLedgerMoneyHistory]:
        histories: list[ThsLedgerMoneyHistory] = []
        failures: list[str] = []
        for account in accounts:
            try:
                histories.append(
                    self.data_source.fetch_money_history(
                        account, start_date=window_start, end_date=today
                    )
                )
            except Exception as exc:  # noqa: BLE001 - 单账户失败不拖垮其它账户
                failures.append(f"{account.account_id}({account.name}): {exc}")
        if not histories:
            raise ThsLedgerSyncError("所有账户的流水都拉取失败：" + "; ".join(failures))
        if failures:
            result.warnings.extend(f"账户流水拉取失败 {item}" for item in failures)
        return histories

    def _retain_raw(
        self,
        duckdb_db: Session,
        batch_id: int,
        accounts: list[ThsLedgerAccount],
        histories: list[ThsLedgerMoneyHistory],
        today: date,
        result: ThsLedgerSyncResult,
    ) -> None:
        names = {account.account_id: account.name for account in accounts}
        for history in histories:
            payload = {
                "account_id": history.account_id,
                "account_name": names.get(history.account_id),
                "pages": list(history.raw_pages),
            }
            digest = hashlib.sha256(
                json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
            ).hexdigest()
            self.vendor_snapshot_repository.add_if_changed(
                duckdb_db,
                RawVendorSnapshot(
                    batch_id=batch_id,
                    source_name=SOURCE_NAME,
                    dataset=DATASET_TRADES,
                    snapshot_date=today,
                    raw_payload=payload,
                    row_hash=digest,
                ),
            )

    def _retain_position_raw(
        self,
        duckdb_db: Session,
        batch_id: int,
        snapshots: list[ThsLedgerAccountSnapshot],
        today: date,
        result: ThsLedgerSyncResult,
    ) -> None:
        for snapshot in snapshots:
            payload = {
                "account_id": snapshot.account_id,
                "status": snapshot.status,
                "payload": snapshot.raw,
            }
            digest = hashlib.sha256(
                json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode(
                    "utf-8"
                )
            ).hexdigest()
            self.vendor_snapshot_repository.add_if_changed(
                duckdb_db,
                RawVendorSnapshot(
                    batch_id=batch_id,
                    source_name=SOURCE_NAME,
                    dataset=DATASET_POSITIONS,
                    snapshot_date=today,
                    raw_payload=payload,
                    row_hash=digest,
                ),
            )

    def _write_trades(
        self,
        positions_db: Session,
        book: PositionBook,
        histories: list[ThsLedgerMoneyHistory],
        result: ThsLedgerSyncResult,
    ) -> None:
        existing = {
            trade.idempotency_key: trade
            for trade in positions_db.scalars(
                select(PositionTrade).where(PositionTrade.book_id == book.id)
            )
        }
        for history in histories:
            for op_name, count in history.ignored_ops.items():
                result.ignored_ops[op_name] = result.ignored_ops.get(op_name, 0) + count
            for trade in history.trades:
                result.trades_fetched += 1
                key = self._idempotency_key(trade)
                current = existing.get(key)
                if current is not None:
                    result.trades_duplicated += 1
                    # 早先一批同步没有名称列；补回名称不算新流水。
                    if not current.security_name and trade.security_name:
                        current.security_name = trade.security_name
                    continue
                row = PositionTrade(
                    book_id=book.id,
                    symbol=trade.symbol,
                    security_name=trade.security_name or None,
                    side=trade.side,
                    quantity=trade.quantity,
                    price_quants=trade.price_quants,
                    fee_quants=trade.fee_quants,
                    trade_date=trade.trade_date,
                    note=self._trade_note(trade),
                    idempotency_key=key,
                    source_name=SOURCE_NAME,
                )
                positions_db.add(row)
                existing[key] = row
                result.trades_inserted += 1
        positions_db.flush()

    @staticmethod
    def _idempotency_key(trade: ThsLedgerTrade) -> str:
        base = f"ths:{trade.account_id}:{trade.fingerprint}"
        if len(base) <= 100:
            return base
        return f"ths:{hashlib.sha256(base.encode('utf-8')).hexdigest()}"

    @staticmethod
    def _trade_note(trade: ThsLedgerTrade) -> str:
        parts = [trade.op_name]
        if trade.security_name:
            parts.append(trade.security_name)
        parts.append(f"来源账户 {trade.account_id}")
        return " · ".join(parts)

    def _write_snapshots(
        self,
        positions_db: Session,
        book: PositionBook,
        snapshots: list[ThsLedgerAccountSnapshot],
        today: date,
        result: ThsLedgerSyncResult,
    ) -> None:
        rows: list[PositionSourceSnapshot] = []
        for snapshot in snapshots:
            result.snapshot_status[snapshot.account_id] = snapshot.status
            for position in snapshot.positions:
                digest = hashlib.sha256(
                    json.dumps(
                        [
                            snapshot.account_id,
                            today.isoformat(),
                            position.symbol,
                            position.quantity,
                            position.average_cost_quants,
                            position.reported_market_value_quants,
                        ],
                        ensure_ascii=False,
                    ).encode("utf-8")
                ).hexdigest()
                rows.append(
                    PositionSourceSnapshot(
                        book_id=book.id,
                        source_name=SOURCE_NAME,
                        source_account_id=snapshot.account_id,
                        snapshot_date=today,
                        symbol=position.symbol,
                        security_name=position.security_name,
                        quantity=position.quantity,
                        average_cost_quants=position.average_cost_quants,
                        reported_market_value_quants=position.reported_market_value_quants,
                        currency="CNY",
                        row_hash=digest,
                    )
                )
        if rows:
            inserted, _ = self.snapshot_repository.upsert_many(
                positions_db, snapshots=rows
            )
            result.snapshot_rows = inserted
        if snapshots and all(
            snapshot.status == "empty" for snapshot in snapshots
        ):
            result.warnings.append(
                "账本持仓接口返回 0 持仓（持仓未上传或接口无数据），已按资金流水重放为准"
            )
        for snapshot in snapshots:
            if snapshot.status == "unparsed":
                result.warnings.append(
                    f"持仓快照结构无法解析：账户 {snapshot.account_id}，"
                    f"{snapshot.unparsed_rows} 行被跳过"
                )

    def _update_cash(
        self,
        positions_db: Session,
        book: PositionBook,
        snapshots: list[ThsLedgerAccountSnapshot],
        result: ThsLedgerSyncResult,
    ) -> None:
        usable = [s for s in snapshots if s.status in ("ok", "empty")]
        if not usable:
            result.warnings.append("持仓接口全部不可用，现金未更新")
            return
        total = sum(s.available_funds_quants for s in usable)
        book.cash_quants = total
        result.cash = from_quants(total)
        self.book_repository.save_book(positions_db, book=book)

    def _verify(
        self,
        positions_db: Session,
        book: PositionBook,
        accounts: list[ThsLedgerAccount],
        today: date,
        result: ThsLedgerSyncResult,
    ) -> None:
        trades = list(
            positions_db.scalars(
                select(PositionTrade)
                .where(PositionTrade.book_id == book.id)
                .order_by(PositionTrade.trade_date, PositionTrade.id)
            )
        )
        ledger = replay_ledger(trades)
        result.replayed_positions = {
            symbol: position.quantity
            for symbol, position in sorted(ledger.items())
            if position.quantity > 0
        }
        negative = [
            symbol for symbol, position in ledger.items() if position.quantity < 0
        ]
        if negative:
            result.warnings.append(f"重放出现负持仓（流水缺失）：{sorted(negative)}")

        snapshot_rows = self.snapshot_repository.latest_snapshot_rows(
            positions_db, book_id=book.id
        )
        snapshot_symbols = {row.symbol for row in snapshot_rows}
        if snapshot_symbols:
            only_replay = sorted(set(result.replayed_positions) - snapshot_symbols)
            only_snapshot = sorted(snapshot_symbols - set(result.replayed_positions))
            if only_replay or only_snapshot:
                result.warnings.append(
                    "流水重放与账本持仓快照不一致："
                    f"仅重放 {only_replay}；仅快照 {only_snapshot}"
                )

        try:
            day_profit_symbols = self.data_source.fetch_day_profit_symbols(
                accounts, trade_date=today
            )
        except Exception as exc:  # noqa: BLE001 - 校验失败不该让同步整体失败
            result.warnings.append(f"当日盈亏校验不可用：{exc}")
            return
        outside = sorted(day_profit_symbols - set(result.replayed_positions))
        if outside:
            result.warnings.append(
                f"当日盈亏出现重放外的标的，说明流水可能不完整：{outside}"
            )


def run_ths_ledger_sync(
    *,
    session_factory,
    positions_session_factory,
    trade_date: date | None = None,
) -> ThsLedgerSyncResult:
    """供调度器调用的便捷入口，各自建立会话。"""

    duckdb_db = session_factory()
    positions_db = positions_session_factory()
    try:
        return ThsLedgerSyncService().sync(duckdb_db, positions_db, trade_date=trade_date)
    finally:
        positions_db.close()
        duckdb_db.close()
