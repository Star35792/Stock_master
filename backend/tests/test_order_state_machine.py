from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.database.base import Base
from app.database.session import SCHEMAS
from app.services.order_state_machine import (
    OrderStateMachineConflict,
    OrderStateMachineService,
)
from app.services.simulated_order_router import SimulatedOrderRouter
from app.services.trading_circuit import TradingCircuitService, TradingHalted
from app.trade.order_state import OrderStateError

TRADE_DATE = date(2026, 7, 17)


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


def _order_kwargs(**overrides):
    kwargs = dict(
        client_order_id="c1",
        account_id=1,
        venue="paper",
        symbol="AAA",
        side="buy",
        order_type="limit",
        limit_price=Decimal("10"),
        order_quantity=100,
        trade_date=TRADE_DATE,
        idempotency_key="k1",
    )
    kwargs.update(overrides)
    return kwargs


def _bar(open_price: Decimal = Decimal("10")):
    return SimpleNamespace(
        open=open_price,
        high=open_price,
        low=open_price,
        close=open_price,
        pre_close=open_price,
        limit_up=None,
        limit_down=None,
        is_suspended=False,
        special_treatment_status=None,
    )


def _create(svc, db, **overrides):
    return svc.create_order(db, **_order_kwargs(**overrides))


# --- create_order 幂等与校验 ---


def test_create_order_sets_created(session_factory) -> None:
    db = session_factory()
    svc = OrderStateMachineService()
    order = _create(svc, db)
    assert order.status == "created"
    assert order.filled_quantity == 0
    assert order.client_order_id == "c1"


def test_create_order_replays_same_client_order_id(session_factory) -> None:
    db = session_factory()
    svc = OrderStateMachineService()
    first = _create(svc, db)
    second = _create(svc, db)
    assert first.id == second.id


def test_create_order_conflicts_on_different_request(session_factory) -> None:
    db = session_factory()
    svc = OrderStateMachineService()
    _create(svc, db)
    with pytest.raises(OrderStateMachineConflict):
        _create(svc, db, symbol="BBB")


def test_create_order_validates_limit_price(session_factory) -> None:
    db = session_factory()
    svc = OrderStateMachineService()
    with pytest.raises(ValueError):
        _create(svc, db, order_type="limit", limit_price=None)
    with pytest.raises(ValueError):
        _create(svc, db, side="bogus")


# --- transition ---


def test_submit_transitions_and_records(session_factory) -> None:
    db = session_factory()
    svc = OrderStateMachineService()
    order = _create(svc, db)
    order = svc.submit(db, order=order, idempotency_key="k:submit")
    assert order.status == "submitted"


def test_transition_rejects_illegal_hop(session_factory) -> None:
    db = session_factory()
    svc = OrderStateMachineService()
    order = _create(svc, db)
    order = svc.submit(db, order=order, idempotency_key="k:submit")
    order = svc.transition(db, order=order, to_status="filled", idempotency_key="k:fill")
    with pytest.raises(OrderStateError):
        svc.transition(db, order=order, to_status="cancelled", idempotency_key="k:bad")


def test_reject_sets_reason(session_factory) -> None:
    db = session_factory()
    svc = OrderStateMachineService()
    order = _create(svc, db)
    order = svc.reject(db, order=order, reason="no_market_data", idempotency_key="k:rej")
    assert order.status == "rejected"
    assert order.rejection_reason == "no_market_data"


def test_cancel_from_created(session_factory) -> None:
    db = session_factory()
    svc = OrderStateMachineService()
    order = _create(svc, db)
    order = svc.cancel(db, order=order, reason="user", idempotency_key="k:cancel")
    assert order.status == "cancelled"


def test_cancel_after_filled_rejected(session_factory) -> None:
    db = session_factory()
    svc = OrderStateMachineService()
    order = _create(svc, db)
    order = svc.submit(db, order=order, idempotency_key="k:submit")
    order = svc.transition(db, order=order, to_status="filled", idempotency_key="k:fill")
    with pytest.raises(OrderStateError):
        svc.cancel(db, order=order, reason="user", idempotency_key="k:cancel")


# --- router 端到端 ---


def test_router_fills_limit_order(session_factory) -> None:
    db = session_factory()
    router = SimulatedOrderRouter()
    read = router.submit(
        db,
        client_order_id="c1",
        account_id=1,
        symbol="AAA",
        side="buy",
        order_type="limit",
        limit_price=Decimal("10"),
        order_quantity=100,
        trade_date=TRADE_DATE,
        bar=_bar(),
        idempotency_key="k1",
    )
    assert read.status == "filled"
    assert read.filled_quantity == 100


def test_router_rejects_when_limit_not_reached(session_factory) -> None:
    db = session_factory()
    router = SimulatedOrderRouter()
    read = router.submit(
        db,
        client_order_id="c1",
        account_id=1,
        symbol="AAA",
        side="buy",
        order_type="limit",
        limit_price=Decimal("9"),
        order_quantity=100,
        trade_date=TRADE_DATE,
        bar=_bar(open_price=Decimal("10")),
        idempotency_key="k1",
    )
    assert read.status == "rejected"
    assert read.rejection_reason == "limit_price_not_reached"


def test_router_partial_fill(session_factory) -> None:
    db = session_factory()
    router = SimulatedOrderRouter()
    read = router.submit(
        db,
        client_order_id="c1",
        account_id=1,
        symbol="AAA",
        side="buy",
        order_type="limit",
        limit_price=Decimal("10"),
        order_quantity=100,
        trade_date=TRADE_DATE,
        bar=_bar(),
        max_fill_quantity=30,
        idempotency_key="k1",
    )
    assert read.status == "partial_filled"
    assert read.filled_quantity == 30


def test_router_replays_terminal_order(session_factory) -> None:
    db = session_factory()
    router = SimulatedOrderRouter()
    kwargs = dict(
        client_order_id="c1",
        account_id=1,
        symbol="AAA",
        side="buy",
        order_type="limit",
        limit_price=Decimal("10"),
        order_quantity=100,
        trade_date=TRADE_DATE,
        bar=_bar(),
        idempotency_key="k1",
    )
    first = router.submit(db, **kwargs)
    second = router.submit(db, **kwargs)
    assert first.status == "filled"
    assert second.order_id == first.order_id
    assert second.status == "filled"


class _HaltedCircuit(TradingCircuitService):
    def assert_not_halted(self, db) -> None:
        raise TradingHalted("manual")


def test_router_rejects_when_circuit_halted(session_factory) -> None:
    db = session_factory()
    router = SimulatedOrderRouter(circuit_service=_HaltedCircuit())
    with pytest.raises(TradingHalted, match="manual"):
        router.submit(
            db,
            client_order_id="c1",
            account_id=1,
            symbol="AAA",
            side="buy",
            order_type="limit",
            limit_price=Decimal("10"),
            order_quantity=100,
            trade_date=TRADE_DATE,
            bar=_bar(),
            idempotency_key="k1",
        )


def test_market_order_fills_at_open(session_factory) -> None:
    db = session_factory()
    router = SimulatedOrderRouter()
    read = router.submit(
        db,
        client_order_id="c1",
        account_id=1,
        symbol="AAA",
        side="buy",
        order_type="market",
        order_quantity=100,
        trade_date=TRADE_DATE,
        bar=_bar(open_price=Decimal("10")),
        idempotency_key="k1",
    )
    assert read.status == "filled"
    assert read.order_type == "market"
