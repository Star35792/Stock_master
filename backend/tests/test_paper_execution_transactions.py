from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.api.routes import approvals
from app.config.settings import settings
from app.database.base import Base
from app.database.session import SCHEMAS
from app.models.portfolio import PortfolioPlanRecord, PortfolioTargetRecord
from app.models.risk import RiskCheck, RiskCheckOrder
from app.models.trade import (
    OrderStateTransition,
    PaperAccount,
    PaperAccountEquitySnapshot,
    PaperExecutionApproval,
    PaperExecutionBatch,
    PaperFill,
    PaperOrder,
    PaperPosition,
    TradingOrder,
)
from app.repositories.trade import (
    PaperExecutionApprovalRepository,
    PaperTradingRepository,
)
from app.schemas.approval import PaperExecutionCreateRequest
from app.services.paper_approval import (
    CONFIRMATION_POLICY,
    build_approval_hash,
    build_paper_broker,
    build_paper_order_batch,
)
from app.services.paper_equity import PaperEquitySnapshotService
from app.services.paper_execution import PaperExecutionConflict, PaperExecutionService
from app.services.snapshot_hashes import hash_payload
from app.services.trading_circuit import TradingCircuitService, TradingHalted


@pytest.fixture(scope="module")
def session_factory(tmp_path_factory):
    # A file-based DuckDB is required here: these tests open multiple
    # concurrent sessions (and threads), which an in-memory database cannot
    # share across connections.
    db_path = tmp_path_factory.mktemp("paper_exec") / "test.duckdb"
    engine = create_engine(f"duckdb:///{db_path}")
    with engine.connect() as conn:
        for schema in SCHEMAS:
            conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {schema}"))
        conn.commit()
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    yield factory
    engine.dispose()


class DatabaseRiskService:
    def validate_current_evaluation(self, db: Session, *, check_id: int):
        check = db.get(RiskCheck, check_id)
        orders = list(
            db.scalars(
                select(RiskCheckOrder)
                .where(RiskCheckOrder.check_id == check_id)
                .order_by(RiskCheckOrder.symbol)
            )
        )
        plan = db.get(PortfolioPlanRecord, check.plan_id)
        targets = list(
            db.scalars(
                select(PortfolioTargetRecord)
                .where(PortfolioTargetRecord.plan_id == plan.id)
                .order_by(PortfolioTargetRecord.symbol)
            )
        )
        equity = db.get(PaperAccountEquitySnapshot, check.equity_snapshot_id)
        return check, orders, plan, targets, equity


class FailOnSecondFillRepository(PaperTradingRepository):
    def __init__(self) -> None:
        self.count = 0

    def save_execution_fill(self, db: Session, **kwargs):
        result = super().save_execution_fill(db, **kwargs)
        self.count += 1
        if self.count == 2:
            raise RuntimeError("fail after second fill flush")
        return result


class FakeDailyBarRepository:
    """Provides a tradable bar so the new execution-day check passes.

    The integration test does not seed ``market.daily_bar``; without this
    fake the execution would short-circuit on a missing execution-day bar
    before reaching the second fill failure the test is asserting.
    """

    def list_by_symbols_on_date(
        self,
        db: Session,
        *,
        symbols,
        trade_date,
        adjust_type,
    ):
        from types import SimpleNamespace as _SN

        return [
            _SN(
                symbol=symbol,
                open=Decimal("10"),
                close=Decimal("10"),
                high=Decimal("10"),
                low=Decimal("10"),
                pre_close=Decimal("10"),
                limit_up=Decimal("20"),
                limit_down=Decimal("1"),
                is_suspended=False,
                special_treatment_status="normal",
                quality_status="trusted",
            )
            for symbol in sorted(symbols)
        ]


class BarrierApprovalRepository(PaperExecutionApprovalRepository):
    def __init__(self, barrier: Barrier) -> None:
        self.barrier = barrier
        self._synced = False

    def get_for_update(self, db: Session, *, approval_id: int):
        # The barrier only forces the initial simultaneous collision. DuckDB's
        # optimistic-concurrency loser retries execute(), which re-enters this
        # method; waiting again would deadlock against the winner that has
        # already moved on, so we synchronize exactly once.
        if not self._synced:
            self._synced = True
            self.barrier.wait(timeout=10)
        return super().get_for_update(db, approval_id=approval_id)


def _seed(session_factory):
    suffix = uuid4().hex
    trade_date = date(2026, 7, 21)
    with session_factory() as db:
        account = PaperAccount(name=f"paper-{suffix}", cash_balance=Decimal("100"))
        db.add(account)
        db.flush()
        plan = PortfolioPlanRecord(
            name=f"plan-{suffix}",
            as_of_date=trade_date,
            parameters={},
            total_equity=Decimal("1100"),
            cash_before=Decimal("100"),
            target_cash=Decimal("99.5"),
            cash_after=Decimal("99.5"),
            code_version=settings.app_code_version,
            idempotency_key=f"plan-{suffix}",
            request_hash="p" * 64,
            input_snapshot={},
        )
        db.add(plan)
        db.flush()
        targets = [
            PortfolioTargetRecord(
                plan_id=plan.id,
                symbol="AAA",
                security_type="stock",
                industry="bank",
                requested_weight=Decimal("0.5"),
                constrained_weight=Decimal("0.5"),
                final_weight=Decimal("0.5"),
                current_quantity=100,
                target_quantity=50,
                order_quantity=-50,
                price=Decimal("10"),
                reasons=[],
            ),
            PortfolioTargetRecord(
                plan_id=plan.id,
                symbol="BBB",
                security_type="stock",
                industry="bank",
                requested_weight=Decimal("0.5"),
                constrained_weight=Decimal("0.5"),
                final_weight=Decimal("0.5"),
                current_quantity=0,
                target_quantity=50,
                order_quantity=50,
                price=Decimal("10"),
                reasons=[],
            ),
        ]
        db.add_all(targets)
        equity = PaperAccountEquitySnapshot(
            account_id=account.id,
            valuation_date=trade_date,
            cash_balance=Decimal("100"),
            positions_market_value=Decimal("1000"),
            total_equity=Decimal("1100"),
            high_watermark=Decimal("1100"),
            drawdown=Decimal("0"),
            previous_snapshot_id=None,
            monitoring_start_date=trade_date,
            observation_count=20,
            history_status="continuous",
            account_snapshot_hash="a" * 64,
            market_snapshot_hash="m" * 64,
            valuation_hash="v" * 64,
            valuation_policy={},
            code_version=settings.app_code_version,
            idempotency_key=f"equity-{suffix}",
            request_hash="u" * 64,
        )
        db.add(equity)
        db.flush()
        check = RiskCheck(
            plan_id=plan.id,
            current_drawdown=Decimal("0"),
            limits={},
            passed=True,
            code_version=settings.app_code_version,
            account_id=account.id,
            equity_snapshot_id=equity.id,
            plan_request_hash=plan.request_hash,
            readiness_account_hash="a" * 64,
            readiness_market_hash="m" * 64,
            readiness_hash="r" * 64,
            readiness_snapshot={},
            adv_snapshot_hash="d" * 64,
            adv_inputs={},
            risk_policy_hash="q" * 64,
            evaluation_hash=hash_payload({"suffix": suffix}),
            evaluation_status="passed",
            idempotency_key=f"risk-{suffix}",
            request_hash="k" * 64,
        )
        db.add(check)
        db.flush()
        risk_orders = [
            RiskCheckOrder(
                check_id=check.id,
                symbol=target.symbol,
                side="sell" if target.order_quantity < 0 else "buy",
                order_quantity=target.order_quantity,
                passed=True,
                rejection_reasons=[],
                rule_results=[{"rule_name": "test", "passed": True}],
                reference_price=target.price,
                current_symbol_weight=Decimal("0.1"),
                projected_symbol_weight=Decimal("0.1"),
                current_industry_weight=Decimal("0.2"),
                projected_industry_weight=Decimal("0.2"),
                average_daily_amount=Decimal("1000000"),
                adv_window=20,
                adv_observation_count=20,
                adv_input_hash="i" * 64,
            )
            for target in targets
        ]
        db.add_all(risk_orders)
        db.flush()
        position = PaperPosition(
            account_id=account.id,
            symbol="AAA",
            quantity=100,
            average_cost=Decimal("10"),
        )
        db.add(position)
        lineage_order = PaperOrder(
            account_id=account.id,
            plan_id=plan.id,
            check_id=check.id,
            symbol="AAA",
            side="buy",
            order_quantity=100,
            reference_price=Decimal("10"),
            trade_date=trade_date - timedelta(days=1),
            status="filled",
            rejection_reason=None,
        )
        db.add(lineage_order)
        db.flush()
        db.add(
            PaperFill(
                order_id=lineage_order.id,
                account_id=account.id,
                symbol="AAA",
                side="buy",
                quantity=100,
                price=Decimal("10"),
                commission=Decimal("0"),
                trade_date=trade_date - timedelta(days=1),
            )
        )
        summary, estimated_cash, order_hash = build_paper_order_batch(
            check=check,
            orders=risk_orders,
            plan=plan,
            targets=targets,
            equity=equity,
            account=account,
            broker=build_paper_broker(),
            execution_day_bars={
                bar.symbol: bar
                for bar in FakeDailyBarRepository().list_by_symbols_on_date(
                    db, symbols={"AAA", "BBB"}, trade_date=trade_date, adjust_type="none"
                )
            },
        )
        approved_at = datetime.now(UTC)
        expires_at = approved_at + timedelta(minutes=5)
        approval = PaperExecutionApproval(
            risk_check_id=check.id,
            plan_id=plan.id,
            account_id=account.id,
            equity_snapshot_id=equity.id,
            status="pending",
            approval_scope="paper_execution",
            actor_type="local_single_user",
            approved_by="local_operator",
            code_version=settings.app_code_version,
            evaluation_hash=check.evaluation_hash,
            plan_request_hash=check.plan_request_hash,
            equity_valuation_hash=equity.valuation_hash,
            readiness_account_hash=check.readiness_account_hash,
            readiness_market_hash=check.readiness_market_hash,
            readiness_hash=check.readiness_hash,
            adv_snapshot_hash=check.adv_snapshot_hash,
            risk_policy_hash=check.risk_policy_hash,
            order_batch_hash=order_hash,
            approval_hash=build_approval_hash(
                check=check,
                equity=equity,
                order_batch_hash=order_hash,
                approved_at=approved_at,
                expires_at=expires_at,
            ),
            order_summary=summary,
            confirmation_policy={
                **CONFIRMATION_POLICY,
                "estimated_cash_after": str(estimated_cash),
            },
            approved_at=approved_at,
            expires_at=expires_at,
            idempotency_key=f"approval-{suffix}",
            request_hash="j" * 64,
        )
        db.add(approval)
        db.commit()
        return approval.id, approval.approval_hash, account.id


def test_rolls_back_second_fill_failure(session_factory) -> None:
    approval_id, approval_hash, account_id = _seed(session_factory)
    service = PaperExecutionService(
        paper_repository=FailOnSecondFillRepository(),
        risk_service=DatabaseRiskService(),
        daily_bar_repository=FakeDailyBarRepository(),
    )

    with session_factory() as db, pytest.raises(RuntimeError, match="second fill"):
        service.execute(
            db,
            approval_id=approval_id,
            expected_approval_hash=approval_hash,
            idempotency_key=f"execute-{uuid4().hex}",
        )
        db.commit()
    with session_factory() as db:
        approval = db.get(PaperExecutionApproval, approval_id)
        account = db.get(PaperAccount, account_id)
        position = db.scalar(
            select(PaperPosition).where(
                PaperPosition.account_id == account_id,
                PaperPosition.symbol == "AAA",
            )
        )
        assert approval.status == "pending"
        assert db.scalar(
            select(func.count(TradingOrder.id)).where(TradingOrder.account_id == account_id)
        ) == 0
        assert account.cash_balance == Decimal("100.0000")
        assert position.quantity == 100
        assert (
            db.scalar(
                select(func.count(PaperExecutionBatch.id)).where(
                    PaperExecutionBatch.approval_id == approval_id
                )
            )
            == 0
        )
        assert (
            db.scalar(select(func.count(PaperOrder.id)).where(PaperOrder.account_id == account_id))
            == 1
        )
        assert (
            db.scalar(select(func.count(PaperFill.id)).where(PaperFill.account_id == account_id))
            == 1
        )


def test_concurrent_same_key_replays_one_batch(session_factory) -> None:
    approval_id, approval_hash, account_id = _seed(session_factory)
    barrier = Barrier(2)
    key = f"execute-{uuid4().hex}"

    def run_execution():
        service = PaperExecutionService(
            approval_repository=BarrierApprovalRepository(barrier),
            risk_service=DatabaseRiskService(),
            daily_bar_repository=FakeDailyBarRepository(),
        )
        with session_factory() as db:
            result = service.execute(
                db,
                approval_id=approval_id,
                expected_approval_hash=approval_hash,
                idempotency_key=key,
            )
            db.commit()
            return result.execution_id

    with ThreadPoolExecutor(max_workers=2) as executor:
        execution_ids = list(executor.map(lambda _: run_execution(), range(2)))

    assert execution_ids[0] == execution_ids[1]
    with session_factory() as db:
        orders = list(db.scalars(select(TradingOrder).where(TradingOrder.account_id == account_id)))
        assert len(orders) == 2
        assert all(order.status == "filled" and order.filled_quantity == 50 for order in orders)
        for order in orders:
            assert list(db.scalars(
                select(OrderStateTransition.to_status)
                .where(OrderStateTransition.trading_order_id == order.id)
                .order_by(OrderStateTransition.id)
            )) == ["submitted", "filled"]
        assert (
            db.scalar(
                select(func.count(PaperExecutionBatch.id)).where(
                    PaperExecutionBatch.approval_id == approval_id
                )
            )
            == 1
        )


def test_rejected_batch_requires_complete_before_after_state(
    session_factory,
) -> None:
    approval_id, _, _ = _seed(session_factory)
    now = datetime.now(UTC)
    with session_factory() as db:
        approval = db.get(PaperExecutionApproval, approval_id)
        db.add(
            PaperExecutionBatch(
                approval_id=approval.id,
                risk_check_id=approval.risk_check_id,
                plan_id=approval.plan_id,
                account_id=approval.account_id,
                equity_snapshot_id=approval.equity_snapshot_id,
                status="rejected",
                execution_mode="paper",
                actor_type="local_single_user",
                executed_by="local_operator",
                code_version=settings.app_code_version,
                approval_hash=approval.approval_hash,
                evaluation_hash=approval.evaluation_hash,
                order_batch_hash=approval.order_batch_hash,
                execution_policy_hash="x" * 64,
                account_state_hash_before="a" * 64,
                account_state_hash_after=None,
                execution_hash="z" * 64,
                cash_before=None,
                cash_after=None,
                order_count=len(approval.order_summary),
                fill_count=0,
                total_commission=Decimal(),
                input_snapshot=approval.order_summary,
                result_snapshot=[],
                execution_policy={},
                failure_code="test_rejection",
                failure_message="constraint smoke",
                idempotency_key=f"constraint-{uuid4().hex}",
                request_hash="w" * 64,
                started_at=now,
                completed_at=now,
            )
        )
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()


def test_bad_cash_reconciliation_aborts_oms_and_ledger(session_factory):
    class CorruptCashRepository(PaperTradingRepository):
        def save_execution_fill(self, db, **kwargs):
            order, fill = super().save_execution_fill(db, **kwargs)
            kwargs["account"].cash_balance += Decimal("1")
            return order, fill

    approval_id, approval_hash, account_id = _seed(session_factory)
    service = PaperExecutionService(
        paper_repository=CorruptCashRepository(),
        risk_service=DatabaseRiskService(),
        daily_bar_repository=FakeDailyBarRepository(),
    )
    with session_factory() as db, pytest.raises(PaperExecutionConflict, match="reconcile"):
        service.execute(
            db, approval_id=approval_id, expected_approval_hash=approval_hash,
            idempotency_key=f"execution-{uuid4().hex}",
        )
        db.commit()
    with session_factory() as db:
        assert db.get(PaperAccount, account_id).cash_balance == Decimal("100")
        assert db.get(PaperExecutionApproval, approval_id).status == "pending"
        assert not db.scalar(select(TradingOrder).where(TradingOrder.account_id == account_id))
        assert not db.scalar(
            select(PaperExecutionBatch).where(PaperExecutionBatch.account_id == account_id)
        )


@pytest.mark.parametrize(
    "statement,reason",
    [
        (
            "UPDATE trade.paper_account SET cash_balance=cash_balance+1 WHERE id=:account",
            "cash or positions",
        ),
        (
            "UPDATE trade.paper_fill SET commission=commission+"
            "CASE WHEN side='buy' THEN 0.000001 ELSE -0.000001 END "
            "WHERE account_id=:account AND trade_date='2026-07-21'",
            "paper order 0",
        ),
        (
            "UPDATE trade.paper_order SET risk_check_order_id=999999 "
            "WHERE account_id=:account AND execution_index=1",
            "paper order 1",
        ),
        (
            "UPDATE trade.trading_order SET filled_quantity=1 WHERE account_id=:account",
            "OMS order 0",
        ),
    ],
)
def test_route_rolls_back_persisted_drift_and_allows_same_key_retry(
    session_factory, monkeypatch, statement, reason
):
    class CorruptStoredFacts(PaperTradingRepository):
        def save_execution_fill(self, db, **kwargs):
            records = super().save_execution_fill(db, **kwargs)
            if kwargs["execution_index"] == 1:
                # Bypass the ORM identity map. The two fee changes also cancel in
                # the batch totals and are below the cash and average-cost rounding.
                db.execute(text(statement), {"account": kwargs["account"].id})
            return records

    approval_id, approval_hash, account_id = _seed(session_factory)
    service = PaperExecutionService(
        paper_repository=CorruptStoredFacts(), risk_service=DatabaseRiskService(),
        daily_bar_repository=FakeDailyBarRepository(),
    )
    monkeypatch.setattr(approvals, "execution_service", service)
    request = dict(
        approval_id=approval_id, idempotency_key=f"reconcile-{uuid4().hex}",
        payload=PaperExecutionCreateRequest(expected_approval_hash=approval_hash),
    )
    with session_factory() as db:
        with pytest.raises(HTTPException) as exc:
            approvals.execute_paper_approval(db=db, **request)
        assert exc.value.status_code == 409
        assert reason in exc.value.detail
        assert not db.in_transaction()
    with session_factory() as db:
        assert db.get(PaperExecutionApproval, approval_id).status == "pending"
        assert db.get(PaperAccount, account_id).cash_balance == Decimal("100")
        for model, count in (
            (TradingOrder, 0), (PaperExecutionBatch, 0), (PaperOrder, 1), (PaperFill, 1)
        ):
            query = select(func.count(model.id)).where(model.account_id == account_id)
            assert db.scalar(query) == count
        assert db.execute(
            select(PaperPosition.symbol, PaperPosition.quantity)
            .where(PaperPosition.account_id == account_id)
        ).all() == [("AAA", 100)]
    service.paper_repository = PaperTradingRepository()
    with session_factory() as db:
        result = approvals.execute_paper_approval(db=db, **request)
        replay = approvals.execute_paper_approval(db=db, **request)
        assert result.execution_id == replay.execution_id
        assert result.status == "completed" and result.fill_count == 2
        batch = db.get(PaperExecutionBatch, result.execution_id)
        # The original standalone opening fill still lacks a cash anchor.
        assert {item["ledger_audit_status"] for item in batch.result_snapshot} == {"unverifiable"}


def test_daily_loss_halt_and_snapshot_are_one_transaction(session_factory):
    approval_id, approval_hash, account_id = _seed(session_factory)
    trade_date = date(2026, 7, 22)
    calendar = Mock()
    calendar.get_many_on_date.return_value = [SimpleNamespace(exchange="SH", is_open=True)]
    calendar.list_open_dates.return_value = [trade_date]
    securities = Mock()
    securities.get_many.return_value = [SimpleNamespace(symbol="AAA", exchange="SH")]
    bars = Mock()
    # 100 cash + 100 * 9.78 = 1078, exactly a 2% loss on the previous 1100.
    bars.list_by_symbols_on_date_for_update.return_value = [
        SimpleNamespace(
            id=1, symbol="AAA", trade_date=trade_date, adjust_type="none",
            close=Decimal("9.78"), source_name="fixture", quality_status="trusted",
            is_suspect=False, updated_at=datetime.now(UTC),
        )
    ]
    actions = Mock()
    actions.list_for_symbols_date_range.return_value = []
    service = PaperEquitySnapshotService(
        security_repository=securities, calendar_repository=calendar,
        daily_bar_repository=bars, corporate_action_repository=actions,
    )
    circuit = TradingCircuitService()
    request = dict(
        account_id=account_id, valuation_date=trade_date, idempotency_key=f"close-{uuid4().hex}"
    )
    with session_factory() as db:
        result = service.capture(db, **request)
        assert result.valuation_policy["daily_loss_monitor"] == "triggered"
        assert circuit.is_halted(db)
        db.rollback()
    with session_factory() as db:
        assert not circuit.is_halted(db)
        snapshot = service.capture(db, **request)
        db.commit()
    with session_factory() as db:
        assert circuit.is_halted(db)
        with pytest.raises(TradingHalted, match="daily_loss_limit"):
            PaperExecutionService().execute(
                db, approval_id=approval_id, expected_approval_hash=approval_hash,
                idempotency_key=f"halted-{uuid4().hex}",
            )
        circuit.clear(db, actor="operator", idempotency_key=f"clear-{uuid4().hex}")
        db.commit()
    with session_factory() as db:
        assert service.capture(db, **request).snapshot_id == snapshot.snapshot_id
        assert not circuit.is_halted(db)
