from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Path, status

from app.api.dependencies import DatabaseSession, PositionsDatabaseSession
from app.data_sources.mcp_client import McpAuthError, McpError
from app.schemas.position_book import (
    PositionBookCreateRequest,
    PositionBookHoldingsRead,
    PositionBookRead,
    PositionBookUpdateRequest,
    PositionTradeCreateRequest,
    PositionTradeRead,
    ThsLedgerSyncRequest,
    ThsLedgerSyncResultRead,
)
from app.services.position_book import (
    PositionBookConflict,
    PositionBookNotFound,
    PositionBookService,
    PositionBookValidationError,
    PositionTradeNotFound,
)
from app.services.ths_ledger_sync import ThsLedgerSyncError, ThsLedgerSyncService
from app.utils.duckdb_write_lock import DuckDbWriteLockTimeout, duckdb_write_lock

router = APIRouter(prefix="/position-books", tags=["position-books"])
service = PositionBookService()
ths_ledger_sync_service = ThsLedgerSyncService()


@router.get("", response_model=list[PositionBookRead])
def list_position_books(
    positions_db: PositionsDatabaseSession,
) -> list[PositionBookRead]:
    return service.list_books(positions_db)


@router.post(
    "",
    response_model=PositionBookRead,
    status_code=status.HTTP_201_CREATED,
)
def create_position_book(
    positions_db: PositionsDatabaseSession,
    payload: PositionBookCreateRequest,
) -> PositionBookRead:
    try:
        result = service.create_book(positions_db, payload)
        positions_db.commit()
        return result
    except PositionBookConflict as exc:
        positions_db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except PositionBookValidationError as exc:
        positions_db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc
    except Exception:
        positions_db.rollback()
        raise


@router.patch("/{book_id}", response_model=PositionBookRead)
def update_position_book(
    positions_db: PositionsDatabaseSession,
    book_id: Annotated[int, Path(gt=0)],
    payload: PositionBookUpdateRequest,
) -> PositionBookRead:
    try:
        result = service.update_book(positions_db, book_id=book_id, payload=payload)
        positions_db.commit()
        return result
    except PositionBookNotFound as exc:
        positions_db.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PositionBookConflict as exc:
        positions_db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except PositionBookValidationError as exc:
        positions_db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc
    except Exception:
        positions_db.rollback()
        raise


@router.get("/{book_id}/holdings", response_model=PositionBookHoldingsRead)
def get_position_book_holdings(
    positions_db: PositionsDatabaseSession,
    db: DatabaseSession,
    book_id: Annotated[int, Path(gt=0)],
) -> PositionBookHoldingsRead:
    """Holdings valued at the latest trusted DuckDB market prices."""
    try:
        return service.get_holdings(positions_db, db, book_id=book_id)
    except PositionBookNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/{book_id}/trades", response_model=list[PositionTradeRead])
def list_position_trades(
    positions_db: PositionsDatabaseSession,
    book_id: Annotated[int, Path(gt=0)],
) -> list[PositionTradeRead]:
    try:
        return service.list_trades(positions_db, book_id=book_id)
    except PositionBookNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post(
    "/{book_id}/trades",
    response_model=PositionTradeRead,
    status_code=status.HTTP_201_CREATED,
)
def create_position_trade(
    positions_db: PositionsDatabaseSession,
    db: DatabaseSession,
    book_id: Annotated[int, Path(gt=0)],
    payload: PositionTradeCreateRequest,
    idempotency_key: Annotated[
        str,
        Header(alias="Idempotency-Key", min_length=1, max_length=100),
    ],
) -> PositionTradeRead:
    normalized_key = idempotency_key.strip()
    if not normalized_key:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Idempotency-Key must not be blank",
        )
    try:
        result = service.add_trade(
            positions_db,
            db,
            book_id=book_id,
            payload=payload,
            idempotency_key=normalized_key,
        )
        positions_db.commit()
        return result
    except PositionBookNotFound as exc:
        positions_db.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PositionBookConflict as exc:
        positions_db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except PositionBookValidationError as exc:
        positions_db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc
    except Exception:
        positions_db.rollback()
        raise


@router.delete("/{book_id}/trades/{trade_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_position_trade(
    positions_db: PositionsDatabaseSession,
    book_id: Annotated[int, Path(gt=0)],
    trade_id: Annotated[int, Path(gt=0)],
) -> None:
    try:
        service.delete_trade(positions_db, book_id=book_id, trade_id=trade_id)
        positions_db.commit()
    except (PositionBookNotFound, PositionTradeNotFound) as exc:
        positions_db.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PositionBookValidationError as exc:
        positions_db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc
    except Exception:
        positions_db.rollback()
        raise


@router.post(
    "/{book_id}/sync-ths-ledger",
    response_model=ThsLedgerSyncResultRead,
    summary="从同花顺投资账本同步流水到该持仓账本",
)
def sync_ths_ledger(
    positions_db: PositionsDatabaseSession,
    db: DatabaseSession,
    book_id: Annotated[int, Path(gt=0)],
    payload: ThsLedgerSyncRequest | None = None,
) -> ThsLedgerSyncResultRead:
    """拉取同花顺账本的资金流水并幂等写入本账本。

    口径：资金流水重放是权威来源；账本持仓快照只做交叉校验，冲突时通过
    ``warnings`` 暴露，不会静默覆盖重放结果。
    """

    request = payload or ThsLedgerSyncRequest()
    try:
        # 同步会写 raw.import_batch / raw.vendor_snapshot 与 metadata.job_log，
        # 必须和脚本、后台任务共用同一把 DuckDB 写锁。
        with duckdb_write_lock("data/duckdb_write.lock", timeout_seconds=15):
            result = ths_ledger_sync_service.sync(
                db,
                positions_db,
                book_id=book_id,
                start_date=request.start_date,
                trade_date=request.trade_date,
            )
            db.commit()
            positions_db.commit()
        return ThsLedgerSyncResultRead(
            **result.as_metadata(), job_status=result.job_status
        )
    except DuckDbWriteLockTimeout as exc:
        positions_db.rollback()
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="数据库写锁被其它任务占用，请稍后重试同步",
        ) from exc
    except ThsLedgerSyncError as exc:
        positions_db.rollback()
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except McpAuthError as exc:
        positions_db.rollback()
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=(
                f"同花顺账本授权失效：{exc}；"
                "请在 backend/ 下执行 `python -m scripts.ingest.ths_ledger_auth --reauth`"
            ),
        ) from exc
    except McpError as exc:
        positions_db.rollback()
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"同花顺账本 MCP 调用失败：{exc}",
        ) from exc
    except Exception:
        positions_db.rollback()
        db.rollback()
        raise
