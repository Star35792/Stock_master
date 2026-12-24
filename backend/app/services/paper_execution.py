from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.backtest import AShareTradabilityPolicy
from app.config.settings import settings
from app.database.transaction import idempotent_write, retry_on_conflict
from app.repositories.market import DailyBarRepository, SecurityStatusEventRepository
from app.repositories.trade import (
    PaperExecutionApprovalRepository,
    PaperExecutionBatchRepository,
    PaperTradingRepository,
)
from app.repositories.trade.ledger_audit import PaperLedgerAuditRepository
from app.schemas.approval import PaperExecutionOrderRead, PaperExecutionRead
from app.services.order_state_machine import OrderStateMachineConflict, OrderStateMachineService
from app.services.paper_approval import (
    CONFIRMATION_POLICY,
    PAPER_FILL_POLICY,
    build_approval_hash,
    build_paper_broker,
    build_paper_order_batch,
    paper_execution_order,
    paper_trade_block,
)
from app.services.paper_ledger_audit import PaperLedgerAuditService
from app.services.risk_evaluation import (
    BoundRiskEvaluationService,
    RiskEvaluationConflict,
    RiskEvaluationResourceNotFound,
    RiskEvaluationValidationError,
)
from app.services.snapshot_hashes import hash_paper_account_state, hash_payload
from app.services.trading_circuit import TradingCircuitService
from app.trade import BrokerFill, BrokerOrderRequest
from app.trade.order_state import OrderStateError

EXECUTION_POLICY = {
    **PAPER_FILL_POLICY,
    "name": "deterministic_full_fill_paper_execution",
    "version": "v5",
    "code_version": settings.app_code_version,
    "atomicity": "all_orders",
    "average_cost_basis": "fill_price_including_buy_commission",
    "sellability_policy": "same_day_buys_not_sellable_for_all_securities",
    "tradability_policy": "execution_day_bar_and_explicit_status",
    "tradability_policy_name": "a_share_v1",
    "tradability_policy_scope": "require_stock_limits_status_block_st_buy_and_conflicts",
    "order_lifecycle": "approved_full_fill_with_oms_and_ledger_reconciliation",
}


class PaperExecutionConflict(ValueError):
    def __init__(self, message: str, *, existing_execution_id: int | None = None) -> None:
        super().__init__(message)
        self.existing_execution_id = existing_execution_id


class PaperExecutionNotFound(ValueError):
    pass


@dataclass(frozen=True)
class PlannedFill:
    execution_index: int
    risk_check_order_id: int
    order: BrokerOrderRequest
    fill: BrokerFill
    cash_after: Decimal
    position_quantity: int
    average_cost: Decimal


class PaperExecutionBlocked(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class PaperBatchSettlement:
    """Record the broker's one actual fill through the shared OMS, within the batch."""

    def __init__(self) -> None:
        self.oms = OrderStateMachineService()
        self.ledger = PaperLedgerAuditRepository()

    def record(self, db: Session, *, account_id: int, batch_id: int, item: PlannedFill):
        key = f"paper-batch:{batch_id}:{item.execution_index}"
        transaction = db.get_transaction()
        order = self.oms.create_order(
            db,
            client_order_id=key,
            account_id=account_id,
            venue="paper",
            symbol=item.order.symbol,
            side=item.order.side,
            order_type="market",
            order_quantity=item.order.quantity,
            trade_date=item.order.trade_date,
            idempotency_key=key,
        )
        # A standalone OMS call can recover from a uniqueness race via rollback.
        # A nested call must abort the entire batch if that happens (no savepoints).
        if db.get_transaction() is not transaction or order.status != "created":
            raise PaperExecutionConflict("unexpected existing OMS order or transaction change")
        order = self.oms.submit(db, order=order, idempotency_key=f"{key}:submit")
        if db.get_transaction() is not transaction or order.status != "submitted":
            raise PaperExecutionConflict("OMS submission was not atomic with the paper batch")
        if (
            item.fill.symbol != order.symbol
            or item.fill.side != order.side
            or item.fill.quantity != order.order_quantity
            or item.fill.trade_date != order.trade_date
        ):
            raise PaperExecutionConflict("paper broker fill does not match submitted order")
        order.filled_quantity = item.fill.quantity
        order = self.oms.transition(
            db, order=order, to_status="filled", idempotency_key=f"{key}:fill"
        )
        if db.get_transaction() is not transaction or order.status != "filled":
            raise PaperExecutionConflict("OMS fill was not atomic with the paper batch")
        return order.id

    def reconcile(
        self, db: Session, *, batch, planned: list[PlannedFill], results: list[dict]
    ) -> str:
        """Compare stored facts to the approved fills, including errors that net to zero."""
        db.flush()
        facts = self.ledger.get_facts(db, account_id=batch.account_id)
        if facts is None:
            raise PaperExecutionConflict("paper account missing during reconciliation")
        report = PaperLedgerAuditService.audit_facts(facts)
        stored = next((b for b in facts.completed_batches if b.id == batch.id), None)
        if (
            stored is None
            or stored.plan_id != batch.plan_id
            or stored.risk_check_id != batch.risk_check_id
            or stored.cash_before != batch.cash_before
            or stored.cash_after != planned[-1].cash_after
            or stored.order_count != len(planned)
            or report.status == "inconsistent"
            or report.actual_cash_balance != stored.cash_after
            or report.expected_cash_balance != stored.cash_after
        ):
            raise PaperExecutionConflict("paper orders, fills, cash or positions did not reconcile")
        orders = {o.id: o for o in facts.orders if o.execution_batch_id == batch.id}
        fills = {f.order_id: f for f in facts.fills if f.order_id in orders}
        oms = {
            row.id: row for row in self.ledger.paper_oms_orders(
                db, account_id=batch.account_id,
                order_ids={result["oms_order_id"] for result in results},
            )
        }
        for item, result in zip(planned, results, strict=True):
            order = orders.get(result["order_id"])
            fill = fills.get(result["order_id"])
            submitted = oms.get(result["oms_order_id"])
            if (
                order is None
                or fill is None
                or order.execution_index != item.execution_index
                or order.risk_check_order_id != item.risk_check_order_id
                or order.reference_price != item.order.reference_price
                or fill.id != result["fill_id"]
                or item.fill != BrokerFill(
                    symbol=fill.symbol, side=fill.side, trade_date=fill.trade_date,
                    quantity=fill.quantity, price=fill.price, commission=fill.commission,
                )
            ):
                raise PaperExecutionConflict(
                    f"paper order {item.execution_index} did not reconcile"
                )
            if (
                submitted is None
                or submitted.client_order_id != f"paper-batch:{batch.id}:{item.execution_index}"
                or submitted.status != "filled"
                or submitted.order_type != "market"
                or submitted.symbol != fill.symbol
                or submitted.side != fill.side
                or submitted.trade_date != fill.trade_date
                or submitted.order_quantity != fill.quantity
                or submitted.filled_quantity != fill.quantity
            ):
                raise PaperExecutionConflict(f"OMS order {item.execution_index} did not reconcile")
        return report.status


class PaperExecutionService:
    def __init__(
        self,
        *,
        approval_repository: PaperExecutionApprovalRepository | None = None,
        execution_repository: PaperExecutionBatchRepository | None = None,
        paper_repository: PaperTradingRepository | None = None,
        risk_service: BoundRiskEvaluationService | None = None,
        daily_bar_repository: DailyBarRepository | None = None,
        tradability_policy: AShareTradabilityPolicy | None = None,
        circuit_service: TradingCircuitService | None = None,
        status_repository: SecurityStatusEventRepository | None = None,
        settlement: PaperBatchSettlement | None = None,
    ) -> None:
        self.settlement = settlement or PaperBatchSettlement()
        self.status_repository = status_repository or SecurityStatusEventRepository()
        self.approval_repository = approval_repository or PaperExecutionApprovalRepository()
        self.execution_repository = execution_repository or PaperExecutionBatchRepository()
        self.paper_repository = paper_repository or PaperTradingRepository()
        self.risk_service = risk_service or BoundRiskEvaluationService()
        self.daily_bar_repository = daily_bar_repository or DailyBarRepository()
        self.tradability_policy = tradability_policy or AShareTradabilityPolicy()
        self.circuit_service = circuit_service or TradingCircuitService()
        self.broker = build_paper_broker(self.tradability_policy)

    def execute(
        self,
        db: Session,
        *,
        approval_id: int,
        expected_approval_hash: str,
        idempotency_key: str,
    ) -> PaperExecutionRead:
        # DuckDB has no row locks: concurrent executors racing on the same
        # account abort the loser with a write conflict. Retry so the loser
        # re-reads the winner's committed batch and replays it idempotently.
        return retry_on_conflict(
            db,
            lambda: self._execute_once(
                db,
                approval_id=approval_id,
                expected_approval_hash=expected_approval_hash,
                idempotency_key=idempotency_key,
            ),
        )

    def _execute_once(
        self,
        db: Session,
        *,
        approval_id: int,
        expected_approval_hash: str,
        idempotency_key: str,
    ) -> PaperExecutionRead:
        request_hash = hash_payload(
            {
                "approval_id": approval_id,
                "expected_approval_hash": expected_approval_hash,
            }
        )
        existing = self.execution_repository.get_by_idempotency_key(
            db,
            idempotency_key=idempotency_key,
        )
        if existing is not None:
            return self._replay(existing, request_hash=request_hash)
        self.circuit_service.assert_not_halted(db)

        approval = self.approval_repository.get_for_update(db, approval_id=approval_id)
        if approval is None:
            raise PaperExecutionNotFound("paper execution approval not found")
        if approval.approval_hash != expected_approval_hash:
            raise PaperExecutionConflict("acknowledged approval hash does not match")
        now = datetime.now(UTC)
        if approval.status != "pending":
            existing = self.execution_repository.get_by_idempotency_key(
                db,
                idempotency_key=idempotency_key,
            )
            if existing is not None:
                return self._replay(existing, request_hash=request_hash)
            existing = self.execution_repository.get_by_approval_id(
                db,
                approval_id=approval.id,
            )
            raise PaperExecutionConflict(
                f"approval is {approval.status}",
                existing_execution_id=None if existing is None else existing.id,
            )
        if now >= approval.expires_at:
            raise PaperExecutionConflict("approval is expired")
        if (
            approval.approval_scope != "paper_execution"
            or approval.actor_type != "local_single_user"
        ):
            raise PaperExecutionConflict("approval is not valid for local paper execution")
        if (
            self.execution_repository.get_by_approval_id(
                db,
                approval_id=approval_id,
            )
            is not None
        ):
            raise PaperExecutionConflict("approval already has an execution batch")

        try:
            check, risk_orders, plan, targets, equity = (
                self.risk_service.validate_current_evaluation(
                    db,
                    check_id=approval.risk_check_id,
                )
            )
        except RiskEvaluationResourceNotFound as exc:
            raise PaperExecutionNotFound(str(exc)) from exc
        except (RiskEvaluationConflict, RiskEvaluationValidationError) as exc:
            raise PaperExecutionConflict(f"execution state drift: {exc}") from exc

        account = self.paper_repository.get_account_for_update(
            db,
            account_id=approval.account_id,
        )
        if account is None:
            raise PaperExecutionNotFound("paper account not found")
        positions = self.paper_repository.list_positions_for_update(
            db,
            account_id=account.id,
        )
        account_state_hash_before = hash_paper_account_state(
            account.id,
            account.cash_balance,
            positions,
        )
        started_at = datetime.now(UTC)
        execution_day_bars, execution_day_bar_hash = self._load_execution_day_bars(
            db,
            plan=plan,
            orders=risk_orders,
        )
        statuses = self.status_repository.explicit_statuses_on_date(
            db, symbols={order.symbol for order in risk_orders}, trade_date=plan.as_of_date
        )
        rebuilt_summary, estimated_cash, rebuilt_order_hash = build_paper_order_batch(
            check=check,
            orders=risk_orders,
            plan=plan,
            targets=targets,
            equity=equity,
            account=account,
            broker=self.broker,
            execution_day_bars=execution_day_bars,
            statuses=statuses,
        )
        rebuilt_approval_hash = build_approval_hash(
            check=check,
            equity=equity,
            order_batch_hash=rebuilt_order_hash,
            approved_at=approval.approved_at,
            expires_at=approval.expires_at,
        )
        if (
            rebuilt_order_hash != approval.order_batch_hash
            or rebuilt_summary != approval.order_summary
            or rebuilt_approval_hash != approval.approval_hash
            or approval.plan_id != check.plan_id
            or approval.account_id != check.account_id
            or approval.equity_snapshot_id != equity.id
            or check.evaluation_hash != approval.evaluation_hash
            or check.plan_request_hash != approval.plan_request_hash
            or check.readiness_account_hash != approval.readiness_account_hash
            or check.readiness_market_hash != approval.readiness_market_hash
            or check.readiness_hash != approval.readiness_hash
            or check.adv_snapshot_hash != approval.adv_snapshot_hash
            or check.risk_policy_hash != approval.risk_policy_hash
            or equity.valuation_hash != approval.equity_valuation_hash
            or check.code_version != approval.code_version
            or approval.code_version != settings.app_code_version
        ):
            raise PaperExecutionConflict("approved order batch changed before execution")
        if approval.confirmation_policy != {
            **CONFIRMATION_POLICY, "estimated_cash_after": str(estimated_cash)
        }:
            raise PaperExecutionConflict("paper confirmation policy or estimated cash changed")

        try:
            planned, cash_after, state_after, total_commission = self._preflight(
                db,
                account=account,
                positions=positions,
                plan=plan,
                risk_orders=risk_orders,
                approved_orders=rebuilt_summary,
                execution_day_bars=execution_day_bars,
                statuses=statuses,
            )
        except PaperExecutionBlocked as exc:
            return self._save_rejected(
                db,
                approval=approval,
                request_hash=request_hash,
                idempotency_key=idempotency_key,
                account_state_hash_before=account_state_hash_before,
                cash_before=Decimal(account.cash_balance),
                failure_code=exc.code,
                failure_message=str(exc),
                started_at=started_at,
                execution_day_bar_hash=execution_day_bar_hash,
            )

        if cash_after != estimated_cash:
            raise PaperExecutionConflict("paper cash differs from the approved estimate")
        account_state_hash_after = hash_paper_account_state(
            account.id,
            cash_after,
            list(state_after.values()),
        )
        completed_at = datetime.now(UTC)
        execution_policy_hash = hash_payload(
            {**EXECUTION_POLICY, "execution_day_bar_hash": execution_day_bar_hash}
        )
        values = {
            "approval_id": approval.id,
            "risk_check_id": approval.risk_check_id,
            "plan_id": approval.plan_id,
            "account_id": approval.account_id,
            "equity_snapshot_id": approval.equity_snapshot_id,
            "status": "completed",
            "execution_mode": "paper",
            "actor_type": "local_single_user",
            "executed_by": "local_operator",
            "code_version": settings.app_code_version,
            "approval_hash": approval.approval_hash,
            "evaluation_hash": approval.evaluation_hash,
            "order_batch_hash": approval.order_batch_hash,
            "execution_policy_hash": execution_policy_hash,
            "account_state_hash_before": account_state_hash_before,
            "account_state_hash_after": account_state_hash_after,
            "execution_hash": hash_payload({"request_hash": request_hash}),
            "cash_before": Decimal(account.cash_balance),
            "cash_after": cash_after,
            "order_count": len(planned),
            "fill_count": len(planned),
            "total_commission": total_commission,
            "input_snapshot": approval.order_summary,
            "result_snapshot": [],
            "execution_policy": EXECUTION_POLICY,
            "failure_code": None,
            "failure_message": None,
            "idempotency_key": idempotency_key,
            "request_hash": request_hash,
            "started_at": started_at,
            "completed_at": completed_at,
        }
        try:
            with idempotent_write(db):
                batch = self.execution_repository.save(db, values=values)
                results = []
                for item in planned:
                    oms_order_id = self.settlement.record(
                        db, account_id=account.id, batch_id=batch.id, item=item
                    )
                    order_record, fill_record = self.paper_repository.save_execution_fill(
                        db,
                        account=account,
                        plan_id=approval.plan_id,
                        check_id=approval.risk_check_id,
                        risk_check_order_id=item.risk_check_order_id,
                        execution_batch_id=batch.id,
                        execution_index=item.execution_index,
                        order=item.order,
                        fill=item.fill,
                        cash_balance=item.cash_after,
                        position_quantity=item.position_quantity,
                        average_cost=item.average_cost,
                    )
                    results.append(
                        {
                            "execution_index": item.execution_index,
                            "oms_order_id": oms_order_id,
                            "order_id": order_record.id,
                            "fill_id": fill_record.id,
                            "risk_check_order_id": item.risk_check_order_id,
                            "symbol": item.order.symbol,
                            "side": item.order.side,
                            "quantity": item.order.quantity,
                            "reference_price": str(item.order.reference_price),
                            "fill_price": str(item.fill.price),
                            "commission": str(item.fill.commission),
                            "cash_after": str(item.cash_after),
                        }
                    )
                audit_status = self.settlement.reconcile(
                    db, batch=batch, planned=planned, results=results
                )
                for result in results:
                    result["ledger_audit_status"] = audit_status
                batch.result_snapshot = results
                batch.execution_hash = hash_payload(
                    {
                        "approval_hash": approval.approval_hash,
                        "execution_policy_hash": execution_policy_hash,
                        "account_state_hash_before": account_state_hash_before,
                        "account_state_hash_after": account_state_hash_after,
                        "cash_before": str(values["cash_before"]),
                        "cash_after": str(cash_after),
                        "results": results,
                    }
                )
                approval.status = "consumed"
                approval.consumed_at = completed_at
        except (OrderStateMachineConflict, OrderStateError) as exc:
            raise PaperExecutionConflict(f"paper OMS conflict: {exc}") from exc
        except IntegrityError as exc:
            existing = self.execution_repository.get_by_idempotency_key(
                db,
                idempotency_key=idempotency_key,
            )
            if existing is not None:
                return self._replay(existing, request_hash=request_hash)
            raise PaperExecutionConflict("approval already has an execution batch") from exc
        return self._to_read(batch)

    def get(self, db: Session, *, execution_id: int) -> PaperExecutionRead:
        batch = self.execution_repository.get(db, execution_id=execution_id)
        if batch is None:
            raise PaperExecutionNotFound("paper execution batch not found")
        return self._to_read(batch)

    def get_by_approval(self, db: Session, *, approval_id: int) -> PaperExecutionRead:
        batch = self.execution_repository.get_by_approval_id(
            db,
            approval_id=approval_id,
        )
        if batch is None:
            raise PaperExecutionNotFound("paper execution batch not found")
        return self._to_read(batch)

    def _preflight(
        self,
        db,
        *,
        account,
        positions,
        plan,
        risk_orders,
        approved_orders,
        execution_day_bars,
        statuses,
    ):
        position_state = {
            position.symbol: {
                "symbol": position.symbol,
                "quantity": position.quantity,
                "average_cost": Decimal(position.average_cost),
            }
            for position in positions
        }
        cash = Decimal(account.cash_balance)
        total_commission = Decimal()
        planned = []
        sell_lineage_checked = set()
        for execution_index, risk_order in enumerate(paper_execution_order(risk_orders)):
            self._assert_execution_day_tradable(
                plan=plan,
                risk_order=risk_order,
                execution_day_bars=execution_day_bars,
                status=statuses.get(risk_order.symbol),
            )
            order = BrokerOrderRequest(
                symbol=risk_order.symbol,
                side=risk_order.side,
                quantity=abs(risk_order.order_quantity),
                reference_price=Decimal(risk_order.reference_price),
                trade_date=plan.as_of_date,
                bar=execution_day_bars.get(risk_order.symbol),
            )
            # No fill callback may escape a preflight that can still reject or roll back.
            fill = self.broker.execute_with_tradability(order, enforce_tradability=True)
            approved = approved_orders[execution_index]
            if (
                approved["risk_check_order_id"] != risk_order.id
                or fill.symbol != approved["symbol"]
                or fill.side != approved["side"]
                or fill.quantity != abs(approved["signed_quantity"])
                or fill.trade_date != order.trade_date
                or fill.price != Decimal(approved["estimated_fill_price"])
                or fill.commission != Decimal(approved["estimated_commission"])
            ):
                raise PaperExecutionConflict(f"{order.symbol} fill differs from the approved order")
            if (
                (order.bar.limit_up is not None and fill.price > order.bar.limit_up)
                or (order.bar.limit_down is not None and fill.price < order.bar.limit_down)
            ):
                raise PaperExecutionBlocked(
                    "fill_outside_daily_limits", f"{order.symbol} fill exceeds the price band"
                )
            current = position_state.get(
                order.symbol,
                {"symbol": order.symbol, "quantity": 0, "average_cost": Decimal()},
            )
            amount = Decimal(fill.quantity) * fill.price
            if order.side == "sell":
                if order.symbol not in sell_lineage_checked:
                    if (
                        self.paper_repository.net_filled_quantity(
                            db,
                            account_id=account.id,
                            symbol=order.symbol,
                        )
                        != current["quantity"]
                    ):
                        raise PaperExecutionBlocked(
                            "unknown_position_sellability",
                            f"{order.symbol} position lacks complete fill lineage",
                        )
                    sell_lineage_checked.add(order.symbol)
                bought_today = self.paper_repository.bought_quantity_on_date(
                    db,
                    account_id=account.id,
                    symbol=order.symbol,
                    trade_date=plan.as_of_date,
                )
                available_quantity = max(0, current["quantity"] - bought_today)
                if fill.quantity > available_quantity:
                    raise PaperExecutionBlocked(
                        "insufficient_available_position",
                        f"{order.symbol} sell quantity exceeds conservative T+1 availability",
                    )
                quantity_after = current["quantity"] - fill.quantity
                average_cost = Decimal() if quantity_after == 0 else current["average_cost"]
                cash += amount - fill.commission
            else:
                required_cash = amount + fill.commission
                if cash < required_cash:
                    raise PaperExecutionBlocked(
                        "insufficient_cash",
                        f"{order.symbol} buy requires more cash than the simulated account has",
                    )
                quantity_after = current["quantity"] + fill.quantity
                average_cost = (
                    Decimal(current["quantity"]) * current["average_cost"]
                    + amount
                    + fill.commission
                ) / Decimal(quantity_after)
                cash -= required_cash
            cash = cash.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
            average_cost = average_cost.quantize(
                Decimal("0.000001"),
                rounding=ROUND_HALF_UP,
            )
            current = {
                "symbol": order.symbol,
                "quantity": quantity_after,
                "average_cost": average_cost,
            }
            position_state[order.symbol] = current
            total_commission += fill.commission
            total_commission = total_commission.quantize(
                Decimal("0.000001"),
                rounding=ROUND_HALF_UP,
            )
            planned.append(
                PlannedFill(
                    execution_index=execution_index,
                    risk_check_order_id=risk_order.id,
                    order=order,
                    fill=fill,
                    cash_after=cash,
                    position_quantity=quantity_after,
                    average_cost=average_cost,
                )
            )
        return planned, cash, position_state, total_commission

    def _load_execution_day_bars(self, db, *, plan, orders):
        """Read trusted ``none`` bars for the execution day.

        Returns a ``{symbol: bar}`` map plus a stable hash that the execution
        batch records as part of its policy. The hash binds the run to the
        exact execution-day market snapshot the broker saw; any later change
        to those rows invalidates the batch and forces a fresh approval.
        """
        symbols = {order.symbol for order in orders}
        if not symbols:
            return {}, hash_payload(
                {"plan_as_of_date": plan.as_of_date.isoformat(), "symbols": []}
            )
        bars = self.daily_bar_repository.list_by_symbols_on_date(
            db,
            symbols=symbols,
            trade_date=plan.as_of_date,
            adjust_type="none",
        )
        bar_by_symbol = {bar.symbol: bar for bar in bars}
        bar_hash = self._hash_execution_day_bars(plan, bar_by_symbol)
        return bar_by_symbol, bar_hash

    @staticmethod
    def _hash_execution_day_bars(plan, bar_by_symbol) -> str:
        bar_records = []
        for symbol in sorted(bar_by_symbol):
            bar = bar_by_symbol[symbol]
            bar_records.append(
                {
                    "symbol": symbol,
                    "open": str(getattr(bar, "open", None) or ""),
                    "high": str(getattr(bar, "high", None) or ""),
                    "low": str(getattr(bar, "low", None) or ""),
                    "close": str(getattr(bar, "close", None) or ""),
                    "pre_close": str(getattr(bar, "pre_close", None) or ""),
                    "limit_up": str(getattr(bar, "limit_up", None) or ""),
                    "limit_down": str(getattr(bar, "limit_down", None) or ""),
                    "is_suspended": bool(getattr(bar, "is_suspended", False)),
                    "special_treatment_status": getattr(
                        bar, "special_treatment_status", None
                    ),
                    "quality_status": getattr(bar, "quality_status", ""),
                }
            )
        return hash_payload(
            {
                "plan_as_of_date": plan.as_of_date.isoformat(),
                "bars": bar_records,
            }
        )

    def _assert_execution_day_tradable(
        self, *, plan, risk_order, execution_day_bars, status
    ) -> None:
        bar = execution_day_bars.get(risk_order.symbol)
        if bar is None:
            raise PaperExecutionBlocked(
                "missing_execution_day_bar",
                (
                    f"{risk_order.symbol} has no trusted none daily bar on "
                    f"execution day {plan.as_of_date.isoformat()}; "
                    "A-share tradability cannot be evaluated"
                ),
            )
        reason = paper_trade_block(
            bar, side=risk_order.side, status=status, policy=self.tradability_policy
        )
        if reason:
            raise PaperExecutionBlocked(
                f"{risk_order.side}_blocked_by_execution_day_tradability", reason
            )

    def _save_rejected(
        self,
        db,
        *,
        approval,
        request_hash,
        idempotency_key,
        account_state_hash_before,
        cash_before,
        failure_code,
        failure_message,
        started_at,
        execution_day_bar_hash,
    ):
        completed_at = datetime.now(UTC)
        execution_policy_hash = hash_payload(
            {**EXECUTION_POLICY, "execution_day_bar_hash": execution_day_bar_hash}
        )
        execution_hash = hash_payload(
            {
                "approval_hash": approval.approval_hash,
                "execution_policy_hash": execution_policy_hash,
                "failure_code": failure_code,
                "account_state_hash_before": account_state_hash_before,
            }
        )
        try:
            with idempotent_write(db):
                batch = self.execution_repository.save(
                    db,
                    values={
                        "approval_id": approval.id,
                        "risk_check_id": approval.risk_check_id,
                        "plan_id": approval.plan_id,
                        "account_id": approval.account_id,
                        "equity_snapshot_id": approval.equity_snapshot_id,
                        "status": "rejected",
                        "execution_mode": "paper",
                        "actor_type": "local_single_user",
                        "executed_by": "local_operator",
                        "code_version": settings.app_code_version,
                        "approval_hash": approval.approval_hash,
                        "evaluation_hash": approval.evaluation_hash,
                        "order_batch_hash": approval.order_batch_hash,
                        "execution_policy_hash": execution_policy_hash,
                        "account_state_hash_before": account_state_hash_before,
                        "account_state_hash_after": account_state_hash_before,
                        "execution_hash": execution_hash,
                        "cash_before": cash_before,
                        "cash_after": cash_before,
                        "order_count": len(approval.order_summary),
                        "fill_count": 0,
                        "total_commission": Decimal(),
                        "input_snapshot": approval.order_summary,
                        "result_snapshot": [],
                        "execution_policy": EXECUTION_POLICY,
                        "failure_code": failure_code,
                        "failure_message": failure_message,
                        "idempotency_key": idempotency_key,
                        "request_hash": request_hash,
                        "started_at": started_at,
                        "completed_at": completed_at,
                    },
                )
                approval.status = "consumed"
                approval.consumed_at = completed_at
        except IntegrityError as exc:
            existing = self.execution_repository.get_by_idempotency_key(
                db,
                idempotency_key=idempotency_key,
            )
            if existing is not None:
                return self._replay(existing, request_hash=request_hash)
            existing = self.execution_repository.get_by_approval_id(
                db,
                approval_id=approval.id,
            )
            raise PaperExecutionConflict(
                "approval already has an execution batch",
                existing_execution_id=None if existing is None else existing.id,
            ) from exc
        return self._to_read(batch)

    @staticmethod
    def _replay(batch, *, request_hash: str) -> PaperExecutionRead:
        if batch.request_hash != request_hash:
            raise PaperExecutionConflict(
                "idempotency key was already used with a different request"
            )
        return PaperExecutionService._to_read(batch)

    @staticmethod
    def _to_read(batch) -> PaperExecutionRead:
        return PaperExecutionRead(
            execution_id=batch.id,
            approval_id=batch.approval_id,
            risk_check_id=batch.risk_check_id,
            plan_id=batch.plan_id,
            account_id=batch.account_id,
            equity_snapshot_id=batch.equity_snapshot_id,
            status=batch.status,
            execution_mode=batch.execution_mode,
            actor_type=batch.actor_type,
            executed_by=batch.executed_by,
            code_version=batch.code_version,
            approval_hash=batch.approval_hash,
            evaluation_hash=batch.evaluation_hash,
            order_batch_hash=batch.order_batch_hash,
            execution_policy_hash=batch.execution_policy_hash,
            account_state_hash_before=batch.account_state_hash_before,
            account_state_hash_after=batch.account_state_hash_after,
            execution_hash=batch.execution_hash,
            cash_before=batch.cash_before,
            cash_after=batch.cash_after,
            order_count=batch.order_count,
            fill_count=batch.fill_count,
            total_commission=batch.total_commission,
            failure_code=batch.failure_code,
            failure_message=batch.failure_message,
            started_at=batch.started_at,
            completed_at=batch.completed_at,
            created_at=batch.created_at,
            orders=[PaperExecutionOrderRead.model_validate(item) for item in batch.result_snapshot],
        )
