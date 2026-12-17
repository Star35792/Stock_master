from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.database.base import Base
from app.database.session import SCHEMAS
from app.models.trade import PaperAccount, PaperFill, PaperOrder, PaperPosition
from app.services.paper_broker_ledger import PaperBrokerLedger
from app.trade import (
    BrokerCancelRequest,
    BrokerCash,
    BrokerLedgerNotConfigured,
    BrokerOrderRequest,
    BrokerOrderSnapshot,
    BrokerPosition,
    PaperBrokerAdapter,
)

TRADE_DATE = date(2026, 7, 17)


class FakeLedger:
    def __init__(self, *, cash=None, positions=None, order_states=None) -> None:
        self._cash = cash
        self._positions = positions or []
        self._order_states = order_states or {}

    def load_cash(self):
        return self._cash

    def load_positions(self):
        return self._positions

    def load_order_state(self, order_id: str):
        return self._order_states.get(order_id)


def _order(side: str = "buy") -> BrokerOrderRequest:
    return BrokerOrderRequest(
        symbol="AAA",
        side=side,
        quantity=100,
        reference_price=Decimal("10"),
        trade_date=TRADE_DATE,
    )


def _cancel(order_id: str = "1") -> BrokerCancelRequest:
    return BrokerCancelRequest(order_id=order_id, symbol="AAA", trade_date=TRADE_DATE)


def _snapshot(status: str, filled_quantity: int = 0) -> BrokerOrderSnapshot:
    return BrokerOrderSnapshot(
        order_id="1",
        symbol="AAA",
        side="buy",
        quantity=100,
        filled_quantity=filled_quantity,
        status=status,
        trade_date=TRADE_DATE,
    )


# --- 撤单语义 ---


def test_cancel_not_found() -> None:
    broker = PaperBrokerAdapter(ledger=FakeLedger())
    assert broker.cancel(_cancel()).status == "not_found"


def test_cancel_already_filled() -> None:
    broker = PaperBrokerAdapter(
        ledger=FakeLedger(order_states={"1": _snapshot("filled", filled_quantity=100)})
    )
    assert broker.cancel(_cancel()).status == "already_filled"


def test_cancel_already_cancelled_is_idempotent() -> None:
    broker = PaperBrokerAdapter(
        ledger=FakeLedger(order_states={"1": _snapshot("cancelled")})
    )
    assert broker.cancel(_cancel()).status == "cancelled"


def test_cancel_not_cancellable() -> None:
    broker = PaperBrokerAdapter(
        ledger=FakeLedger(order_states={"1": _snapshot("submitted")})
    )
    assert broker.cancel(_cancel()).status == "not_cancellable"


# --- 查询持仓 / 资金 ---


def test_get_positions_delegates_to_ledger() -> None:
    positions = [
        BrokerPosition(
            symbol="AAA",
            quantity=100,
            available_quantity=100,
            average_cost=Decimal("10"),
        )
    ]
    broker = PaperBrokerAdapter(ledger=FakeLedger(positions=positions))
    assert broker.get_positions() == positions


def test_get_cash_delegates_to_ledger() -> None:
    cash = BrokerCash(balance=Decimal("1000"), available_balance=Decimal("1000"))
    broker = PaperBrokerAdapter(ledger=FakeLedger(cash=cash))
    assert broker.get_cash() == cash


# --- 成交回报订阅 ---


def test_subscribe_fills_fires_on_execute() -> None:
    broker = PaperBrokerAdapter(commission_rate=Decimal("0"), slippage_bps=Decimal("0"))
    received = []
    broker.subscribe_fills(received.append)
    fill = broker.execute(_order())
    assert received == [fill]


# --- ledger 未配置 ---


def test_get_positions_requires_ledger() -> None:
    with pytest.raises(BrokerLedgerNotConfigured):
        PaperBrokerAdapter().get_positions()


def test_get_cash_requires_ledger() -> None:
    with pytest.raises(BrokerLedgerNotConfigured):
        PaperBrokerAdapter().get_cash()


def test_cancel_requires_ledger() -> None:
    with pytest.raises(BrokerLedgerNotConfigured):
        PaperBrokerAdapter().cancel(_cancel())


# --- PaperBrokerLedger 集成（真实 DuckDB）---


@pytest.fixture
def session_factory(tmp_path):
    db_path = tmp_path / "test.duckdb"
    engine = create_engine(f"duckdb:///{db_path}")
    with engine.connect() as conn:
        for schema in SCHEMAS:
            conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {schema}"))
        conn.commit()
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    yield factory
    engine.dispose()


def test_ledger_load_cash_and_positions(session_factory) -> None:
    db = session_factory()
    account = PaperAccount(name="test", cash_balance=Decimal("12345.6789"))
    db.add(account)
    db.flush()
    db.add(
        PaperPosition(
            account_id=account.id,
            symbol="AAA",
            quantity=100,
            average_cost=Decimal("10"),
        )
    )
    db.add(
        PaperPosition(
            account_id=account.id,
            symbol="BBB",
            quantity=0,
            average_cost=Decimal("0"),
        )
    )
    db.commit()

    ledger = PaperBrokerLedger(db, account_id=account.id)
    cash = ledger.load_cash()
    assert cash.balance == Decimal("12345.6789")
    assert cash.available_balance == Decimal("12345.6789")

    positions = ledger.load_positions()
    assert [p.symbol for p in positions] == ["AAA"]
    assert positions[0].quantity == 100
    assert positions[0].available_quantity == 100
    assert positions[0].average_cost == Decimal("10")


def test_ledger_load_order_state(session_factory) -> None:
    db = session_factory()
    account = PaperAccount(name="test", cash_balance=Decimal("0"))
    db.add(account)
    db.flush()
    order = PaperOrder(
        account_id=account.id,
        plan_id=1,
        check_id=1,
        symbol="AAA",
        side="buy",
        order_quantity=100,
        reference_price=Decimal("10"),
        trade_date=TRADE_DATE,
        status="filled",
    )
    db.add(order)
    db.flush()
    db.add(
        PaperFill(
            order_id=order.id,
            account_id=account.id,
            symbol="AAA",
            side="buy",
            quantity=60,
            price=Decimal("10"),
            commission=Decimal("1"),
            trade_date=TRADE_DATE,
        )
    )
    db.commit()

    ledger = PaperBrokerLedger(db, account_id=account.id)
    snapshot = ledger.load_order_state(str(order.id))
    assert snapshot is not None
    assert snapshot.order_id == str(order.id)
    assert snapshot.symbol == "AAA"
    assert snapshot.status == "filled"
    assert snapshot.filled_quantity == 60
    assert snapshot.quantity == 100


def test_ledger_load_order_state_missing_or_invalid(session_factory) -> None:
    db = session_factory()
    ledger = PaperBrokerLedger(db, account_id=1)
    assert ledger.load_order_state("999999") is None
    assert ledger.load_order_state("not-a-number") is None
