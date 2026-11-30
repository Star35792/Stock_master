"""同花顺账本同步：符号归一、transfer_in 语义、幂等入账与账本绑定守卫。"""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.data_sources.ths_ledger import (
    ThsLedgerAccount,
    ThsLedgerAccountSnapshot,
    ThsLedgerMoneyHistory,
    ThsLedgerPositionRow,
    ThsLedgerTrade,
    UnresolvedSymbol,
    resolve_symbol,
)
from app.database.positions_base import PositionsBase
from app.models.positions import PositionBook, PositionTrade
from app.repositories.positions import (
    PositionBookRepository,
    PositionSourceSnapshotRepository,
)
from app.services import ths_ledger_sync as sync_module
from app.services.position_book import replay_ledger
from app.services.ths_ledger_sync import (
    ThsLedgerNotAuthorized,
    ThsLedgerSyncError,
    ThsLedgerSyncService,
)

TRADE_DATE = date(2026, 11, 28)
ACCOUNT = ThsLedgerAccount(
    account_id="178638008", name="股票账户", param="fundKey", group="fund_key"
)


# --------------------------------------------------------------------------- #
# 固定装置
# --------------------------------------------------------------------------- #


@pytest.fixture
def positions_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    PositionsBase.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    try:
        yield session
    finally:
        session.close()


class FakeDataSource:
    def __init__(
        self,
        *,
        histories: dict[str, list[ThsLedgerTrade]],
        snapshots: list[ThsLedgerAccountSnapshot] | None = None,
        day_symbols: set[str] | None = None,
        accounts: list[ThsLedgerAccount] | None = None,
    ) -> None:
        self.histories = histories
        self.snapshots = snapshots or []
        self.day_symbols = day_symbols or set()
        self.accounts = accounts or [ACCOUNT]

    def list_accounts(self) -> list[ThsLedgerAccount]:
        return self.accounts

    def fetch_money_history(
        self, account: ThsLedgerAccount, *, start_date, end_date
    ) -> ThsLedgerMoneyHistory:
        trades = self.histories.get(account.account_id, [])
        return ThsLedgerMoneyHistory(
            account_id=account.account_id, trades=tuple(trades), raw_pages=()
        )

    def fetch_position_snapshot(self, accounts) -> list[ThsLedgerAccountSnapshot]:
        return self.snapshots

    def fetch_day_profit_symbols(self, accounts, *, trade_date) -> set[str]:
        return self.day_symbols


class FakeImportRepository:
    def __init__(self) -> None:
        self.finished: dict | None = None

    def create_batch(self, db, **kwargs):
        return SimpleNamespace(id=7, status="running")

    def finish_batch(self, db, batch, **kwargs) -> None:
        self.finished = kwargs


class FakeVendorSnapshotRepository:
    def __init__(self) -> None:
        self.calls = 0

    def add_if_changed(self, db, snapshot):
        self.calls += 1
        return SimpleNamespace(snapshot_id=self.calls, batch_id=snapshot.batch_id, inserted=True)


@contextmanager
def _fake_logged_job(db, **kwargs):
    job = SimpleNamespace(
        metadata_={},
        status="running",
        rows_read=0,
        rows_inserted=0,
        rows_failed=0,
        error_message=None,
    )
    yield job


@pytest.fixture
def authorized(monkeypatch):
    class _Store:
        def __init__(self, path: str) -> None:
            self.path = path

        def load(self):
            return object()

    monkeypatch.setattr(sync_module, "OAuthTokenStore", _Store)
    monkeypatch.setattr(sync_module, "logged_job", _fake_logged_job)


def _build_service(data_source, *, books=None, snapshots=None) -> ThsLedgerSyncService:
    return ThsLedgerSyncService(
        data_source=data_source,
        book_repository=books or PositionBookRepository(),
        snapshot_repository=snapshots or PositionSourceSnapshotRepository(),
        import_repository=FakeImportRepository(),
        vendor_snapshot_repository=FakeVendorSnapshotRepository(),
    )


def _trade(symbol, side, quantity, price, *, key, trade_date=TRADE_DATE, name="标的"):
    return ThsLedgerTrade(
        account_id=ACCOUNT.account_id,
        trade_date=trade_date,
        op_name={"buy": "买入", "sell": "卖出", "transfer_in": "转入"}[side],
        side=side,
        symbol=symbol,
        security_name=name,
        quantity=quantity,
        price_quants=int(Decimal(price) * 10000),
        amount_quants=int(Decimal(price) * 10000 * quantity),
        fee_quants=0,
        fingerprint=key,
    )


# --------------------------------------------------------------------------- #
# 符号归一
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("601916", "601916.SH"),
        ("002747", "002747.SZ"),
        ("562820", "562820.SH"),
        ("158041", "158041.SZ"),
        ("131800", "131800.SZ"),
        ("920001", "920001.BJ"),
        ("430047", "430047.BJ"),
        ("601916.SH", "601916.SH"),
    ],
)
def test_resolve_symbol_adds_exchange_suffix(raw, expected):
    assert resolve_symbol(raw) == expected


def test_resolve_symbol_refuses_to_guess_unknown_prefix():
    with pytest.raises(UnresolvedSymbol):
        resolve_symbol("777777")


# --------------------------------------------------------------------------- #
# transfer_in 语义
# --------------------------------------------------------------------------- #


def test_transfer_in_adds_quantity_without_touching_total_cost():
    trades = [
        PositionTrade(
            id=1,
            book_id=1,
            symbol="159516.SZ",
            side="buy",
            quantity=4100,
            price_quants=19389,
            fee_quants=0,
            trade_date=date(2026, 7, 1),
            idempotency_key="k1",
            source_name="manual",
        ),
        PositionTrade(
            id=2,
            book_id=1,
            symbol="159516.SZ",
            side="transfer_in",
            quantity=4100,
            price_quants=0,
            fee_quants=0,
            trade_date=date(2026, 7, 9),
            idempotency_key="k2",
            source_name="manual",
        ),
    ]
    position = replay_ledger(trades)["159516.SZ"]
    assert position.quantity == 8200
    # 份额折算只改数量：总成本仍是买入那笔，每股成本被摊薄。
    assert position.cost == Decimal("7949.49")


# --------------------------------------------------------------------------- #
# 账本绑定
# --------------------------------------------------------------------------- #


def test_sync_adopts_single_empty_manual_book(positions_session, authorized):
    book = PositionBook(name="当前持仓", cash_quants=0)
    positions_session.add(book)
    positions_session.flush()

    data_source = FakeDataSource(
        histories={ACCOUNT.account_id: [_trade("601916.SH", "buy", 1000, "3.00", key="a")]},
        snapshots=[
            ThsLedgerAccountSnapshot(
                account_id=ACCOUNT.account_id,
                available_funds_quants=500000,
                reported_market_value_quants=0,
                total_asset_quants=500000,
                total_liability_quants=0,
                status="empty",
            )
        ],
        day_symbols={"601916.SH"},
    )
    result = _build_service(data_source).sync(None, positions_session)

    assert result.book_adopted is True
    assert result.book_id == book.id
    assert result.trades_inserted == 1
    assert result.cash == Decimal("50.0000")
    positions_session.refresh(book)
    assert book.external_key == "ths_ledger"
    assert book.source_name == "ths_ledger"


def test_sync_refuses_to_overwrite_manual_book_with_trades(positions_session, authorized):
    book = PositionBook(name="手工账本", cash_quants=0)
    positions_session.add(book)
    positions_session.flush()
    positions_session.add(
        PositionTrade(
            book_id=book.id,
            symbol="601916.SH",
            side="buy",
            quantity=100,
            price_quants=30000,
            fee_quants=0,
            trade_date=date(2026, 1, 5),
            idempotency_key="manual-1",
            source_name="manual",
        )
    )
    positions_session.flush()

    service = _build_service(FakeDataSource(histories={}))
    with pytest.raises(ThsLedgerSyncError):
        service.sync(None, positions_session, book_id=book.id)


def test_sync_without_token_is_not_authorized(positions_session, monkeypatch):
    class _EmptyStore:
        def __init__(self, path: str) -> None:
            pass

        def load(self):
            return None

    monkeypatch.setattr(sync_module, "OAuthTokenStore", _EmptyStore)
    service = _build_service(FakeDataSource(histories={}))
    with pytest.raises(ThsLedgerNotAuthorized):
        service.sync(None, positions_session)


# --------------------------------------------------------------------------- #
# 幂等与校验
# --------------------------------------------------------------------------- #


def test_sync_is_idempotent_and_flags_symbol_outside_replay(positions_session, authorized):
    data_source = FakeDataSource(
        histories={
            ACCOUNT.account_id: [
                _trade("601916.SH", "buy", 1000, "3.00", key="a"),
                _trade("002747.SZ", "buy", 300, "28.25", key="b"),
            ]
        },
        snapshots=[
            ThsLedgerAccountSnapshot(
                account_id=ACCOUNT.account_id,
                available_funds_quants=100000,
                reported_market_value_quants=0,
                total_asset_quants=100000,
                total_liability_quants=0,
                status="empty",
            )
        ],
        # 当日盈亏出现重放里没有的标的 => 流水可能不完整，必须报出来。
        day_symbols={"601916.SH", "002747.SZ", "600000.SH"},
    )
    service = _build_service(data_source)

    first = service.sync(None, positions_session)
    assert first.trades_inserted == 2
    assert first.replayed_positions == {"601916.SH": 1000, "002747.SZ": 300}
    assert any("600000.SH" in warning for warning in first.warnings)
    assert first.job_status == "partial"

    second = service.sync(None, positions_session)
    assert second.trades_inserted == 0
    assert second.trades_duplicated == 2
    stored = positions_session.scalars(select(PositionTrade)).all()
    assert len(stored) == 2


def test_sync_records_snapshot_rows_when_endpoint_returns_positions(
    positions_session, authorized
):
    data_source = FakeDataSource(
        histories={ACCOUNT.account_id: [_trade("601916.SH", "buy", 1000, "3.00", key="a")]},
        snapshots=[
            ThsLedgerAccountSnapshot(
                account_id=ACCOUNT.account_id,
                available_funds_quants=0,
                reported_market_value_quants=310000,
                total_asset_quants=310000,
                total_liability_quants=0,
                positions=(
                    ThsLedgerPositionRow(
                        account_id=ACCOUNT.account_id,
                        symbol="601916.SH",
                        security_name="浙商银行",
                        quantity=1000,
                        average_cost_quants=30000,
                        reported_market_value_quants=310000,
                    ),
                ),
                status="ok",
            )
        ],
        day_symbols={"601916.SH"},
    )
    result = _build_service(data_source).sync(None, positions_session)

    assert result.snapshot_rows == 1
    assert result.warnings == []
    assert result.job_status == "success"


def test_snapshot_mismatch_is_surfaced_not_overwritten(positions_session, authorized):
    data_source = FakeDataSource(
        histories={ACCOUNT.account_id: [_trade("601916.SH", "buy", 1000, "3.00", key="a")]},
        snapshots=[
            ThsLedgerAccountSnapshot(
                account_id=ACCOUNT.account_id,
                available_funds_quants=0,
                reported_market_value_quants=0,
                total_asset_quants=0,
                total_liability_quants=0,
                positions=(
                    ThsLedgerPositionRow(
                        account_id=ACCOUNT.account_id,
                        symbol="600000.SH",
                        security_name="浦发银行",
                        quantity=500,
                        average_cost_quants=80000,
                        reported_market_value_quants=400000,
                    ),
                ),
                status="ok",
            )
        ],
        day_symbols={"601916.SH"},
    )
    result = _build_service(data_source).sync(None, positions_session)

    # 重放结果不被快照覆盖。
    assert result.replayed_positions == {"601916.SH": 1000}
    assert any("不一致" in warning for warning in result.warnings)


def test_ignored_ops_are_counted_not_written(positions_session, authorized):
    trade = _trade("601916.SH", "buy", 1000, "3.00", key="a")
    data_source = FakeDataSource(histories={ACCOUNT.account_id: [trade]})

    original = data_source.fetch_money_history

    def _with_ignored(account, *, start_date, end_date):
        history = original(account, start_date=start_date, end_date=end_date)
        return replace(history, ignored_ops={"派息": 2, "缴税": 1})

    data_source.fetch_money_history = _with_ignored  # type: ignore[method-assign]
    result = _build_service(data_source).sync(None, positions_session)

    assert result.ignored_ops == {"派息": 2, "缴税": 1}
    assert result.trades_inserted == 1


# --------------------------------------------------------------------------- #
# HTTP 接口
# --------------------------------------------------------------------------- #


def _noop_write_lock(*args, **kwargs):
    return nullcontext()


def _sync_payload(**overrides):
    payload = {
        "book_id": 1,
        "book_name": "当前持仓",
        "book_adopted": True,
        "accounts": 3,
        "trades_fetched": 147,
        "trades_inserted": 147,
        "trades_duplicated": 0,
        "ignored_ops": {},
        "snapshot_status": {"178638008": "empty"},
        "snapshot_rows": 0,
        "cash": "54940.0300",
        "replayed_positions": {"601916.SH": 3200},
        "warnings": ["账本持仓接口返回 0 持仓"],
    }
    payload.update(overrides)
    return payload


def test_sync_endpoint_returns_sync_result(monkeypatch):
    from fastapi.testclient import TestClient

    from app.api.routes import position_books as routes_module
    from app.main import app as fastapi_app

    class _Service:
        def sync(self, db, positions_db, **kwargs):
            return SimpleNamespace(
                as_metadata=lambda: _sync_payload(),
                job_status="partial",
            )

    monkeypatch.setattr(routes_module, "ths_ledger_sync_service", _Service())
    monkeypatch.setattr(routes_module, "duckdb_write_lock", _noop_write_lock)
    with TestClient(fastapi_app) as client:
        created = client.post(
            "/api/v1/position-books", json={"name": "接口同步账本", "cash": "0"}
        )
        assert created.status_code == 201
        book_id = created.json()["id"]
        response = client.post(f"/api/v1/position-books/{book_id}/sync-ths-ledger")

    assert response.status_code == 200
    body = response.json()
    assert body["trades_inserted"] == 147
    assert body["job_status"] == "partial"


def test_sync_endpoint_maps_expired_authorization_to_401(monkeypatch):
    from fastapi.testclient import TestClient

    from app.api.routes import position_books as routes_module
    from app.data_sources.mcp_client import McpAuthError
    from app.main import app as fastapi_app

    class _Service:
        def sync(self, db, positions_db, **kwargs):
            raise McpAuthError("令牌已过期")

    monkeypatch.setattr(routes_module, "ths_ledger_sync_service", _Service())
    monkeypatch.setattr(routes_module, "duckdb_write_lock", _noop_write_lock)
    with TestClient(fastapi_app) as client:
        created = client.post(
            "/api/v1/position-books", json={"name": "接口授权失败账本", "cash": "0"}
        )
        book_id = created.json()["id"]
        response = client.post(f"/api/v1/position-books/{book_id}/sync-ths-ledger")

    assert response.status_code == 401
    assert "授权" in response.json()["detail"]
