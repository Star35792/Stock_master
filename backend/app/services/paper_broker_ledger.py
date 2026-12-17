from sqlalchemy.orm import Session

from app.repositories.trade import PaperTradingRepository
from app.trade import BrokerCash, BrokerOrderSnapshot, BrokerPosition


class PaperBrokerLedger:
    """Broker-side state backend for the paper broker.

    Reads the local ``paper_account`` / ``paper_position`` / ``paper_order`` /
    ``paper_fill`` tables and translates them into the :class:`BrokerCash` /
    :class:`BrokerPosition` / :class:`BrokerOrderSnapshot` protocol snapshots.
    It is bound to a session and account at construction time so the paper
    broker's query methods stay ``Session``-free.
    """

    def __init__(
        self,
        db: Session,
        *,
        account_id: int,
        repository: PaperTradingRepository | None = None,
    ) -> None:
        self.db = db
        self.account_id = account_id
        self.repository = repository or PaperTradingRepository()

    def load_cash(self) -> BrokerCash:
        account = self.repository.get_account(self.db, account_id=self.account_id)
        if account is None:
            raise ValueError("paper account not found")
        return BrokerCash(balance=account.cash_balance, available_balance=account.cash_balance)

    def load_positions(self) -> list[BrokerPosition]:
        positions = self.repository.list_positions(self.db, account_id=self.account_id)
        return [
            BrokerPosition(
                symbol=position.symbol,
                quantity=position.quantity,
                available_quantity=position.quantity,
                average_cost=position.average_cost,
            )
            for position in positions
        ]

    def load_order_state(self, order_id: str) -> BrokerOrderSnapshot | None:
        try:
            numeric_id = int(order_id)
        except (TypeError, ValueError):
            return None
        order = self.repository.get_order(self.db, order_id=numeric_id)
        if order is None:
            return None
        filled_quantity = self.repository.filled_quantity_for_order(
            self.db,
            order_id=numeric_id,
        )
        return BrokerOrderSnapshot(
            order_id=str(order.id),
            symbol=order.symbol,
            side=order.side,
            quantity=order.order_quantity,
            filled_quantity=filled_quantity,
            status=order.status,
            trade_date=order.trade_date,
        )
