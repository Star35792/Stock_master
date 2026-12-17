from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.trade import TradingCircuit


class TradingCircuitRepository:
    def get(self, db: Session, *, scope: str = "global") -> TradingCircuit | None:
        return db.scalar(select(TradingCircuit).where(TradingCircuit.scope == scope))

    def save(self, db: Session, *, values: dict) -> TradingCircuit:
        circuit = TradingCircuit(**values)
        db.add(circuit)
        db.flush()
        return circuit
