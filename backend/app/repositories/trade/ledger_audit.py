from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import Row, select
from sqlalchemy.orm import Session

from app.models.trade import (
    PaperAccount,
    PaperExecutionBatch,
    PaperFill,
    PaperOrder,
    PaperPosition,
    TradingOrder,
)


@dataclass(frozen=True)
class PaperLedgerAuditFacts:
    account: Row
    orders: Sequence[Row]
    fills: Sequence[Row]
    positions: Sequence[Row]
    completed_batches: Sequence[Row]


class PaperLedgerAuditRepository:
    def paper_oms_orders(
        self, db: Session, *, account_id: int, order_ids: set[int]
    ) -> Sequence[Row]:
        return db.execute(
            select(
                TradingOrder.id, TradingOrder.client_order_id, TradingOrder.symbol,
                TradingOrder.side, TradingOrder.trade_date, TradingOrder.order_quantity,
                TradingOrder.filled_quantity, TradingOrder.status, TradingOrder.order_type,
            ).where(
                TradingOrder.account_id == account_id,
                TradingOrder.venue == "paper",
                TradingOrder.id.in_(order_ids),
            )
        ).all()

    def get_facts(
        self,
        db: Session,
        *,
        account_id: int,
    ) -> PaperLedgerAuditFacts | None:
        # Read stored columns even when the writer holds the same objects in its
        # identity map. Historical approval/result JSON is not used by this audit.
        account = db.execute(
            select(PaperAccount.id, PaperAccount.name, PaperAccount.cash_balance)
            .where(PaperAccount.id == account_id)
        ).one_or_none()
        if account is None:
            return None
        return PaperLedgerAuditFacts(
            account=account,
            orders=db.execute(
                select(
                    PaperOrder.id, PaperOrder.account_id, PaperOrder.symbol, PaperOrder.side,
                    PaperOrder.order_quantity, PaperOrder.reference_price, PaperOrder.status,
                    PaperOrder.trade_date, PaperOrder.execution_batch_id,
                    PaperOrder.execution_index, PaperOrder.plan_id, PaperOrder.check_id,
                    PaperOrder.risk_check_order_id,
                )
                .where(PaperOrder.account_id == account_id)
                .order_by(PaperOrder.trade_date, PaperOrder.id)
            ).all(),
            fills=db.execute(
                select(
                    PaperFill.id, PaperFill.order_id, PaperFill.account_id, PaperFill.symbol,
                    PaperFill.side, PaperFill.quantity, PaperFill.price, PaperFill.commission,
                    PaperFill.trade_date,
                )
                .where(PaperFill.account_id == account_id)
                .order_by(PaperFill.trade_date, PaperFill.id)
            ).all(),
            positions=db.execute(
                select(PaperPosition.symbol, PaperPosition.quantity, PaperPosition.average_cost)
                .where(PaperPosition.account_id == account_id)
                .order_by(PaperPosition.symbol)
            ).all(),
            completed_batches=db.execute(
                select(
                    PaperExecutionBatch.id, PaperExecutionBatch.plan_id,
                    PaperExecutionBatch.risk_check_id, PaperExecutionBatch.cash_before,
                    PaperExecutionBatch.cash_after, PaperExecutionBatch.order_count,
                    PaperExecutionBatch.fill_count, PaperExecutionBatch.total_commission,
                )
                .where(
                    PaperExecutionBatch.account_id == account_id,
                    PaperExecutionBatch.status == "completed",
                )
                .order_by(PaperExecutionBatch.completed_at, PaperExecutionBatch.id)
            ).all(),
        )
