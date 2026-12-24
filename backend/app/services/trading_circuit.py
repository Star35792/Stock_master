"""Global trading kill switch (circuit breaker) service.

A single ``scope='global'`` row in ``trade.trading_circuit`` records whether
trading is halted. The paper execution pipeline consults :meth:`assert_not_halted`
before creating an approval or filling orders; an operator halts or clears the
circuit through :meth:`halt` / :meth:`clear`, and the daily loss monitor halts it
through :meth:`check_daily_loss`.
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.database.transaction import idempotent_write
from app.repositories.trade import TradingCircuitRepository
from app.services.snapshot_hashes import hash_payload

SCOPE = "global"
DEFAULT_DAILY_LOSS_RATIO_LIMIT = Decimal("0.02")


class TradingHalted(RuntimeError):
    def __init__(self, reason: str) -> None:
        super().__init__(f"trading is halted: {reason}")
        self.reason = reason


class TradingCircuitConflict(ValueError):
    pass


@dataclass(frozen=True)
class TradingCircuitRead:
    status: str
    halt_reason: str | None
    daily_loss_ratio_limit: Decimal
    halted_at: datetime | None
    cleared_at: datetime | None
    halted_by: str | None
    cleared_by: str | None


def _to_read(circuit) -> TradingCircuitRead:
    return TradingCircuitRead(
        status=circuit.status,
        halt_reason=circuit.halt_reason,
        daily_loss_ratio_limit=Decimal(circuit.daily_loss_ratio_limit),
        halted_at=circuit.halted_at,
        cleared_at=circuit.cleared_at,
        halted_by=circuit.halted_by,
        cleared_by=circuit.cleared_by,
    )


class TradingCircuitService:
    def __init__(self, *, repository: TradingCircuitRepository | None = None) -> None:
        self.repository = repository or TradingCircuitRepository()

    def is_halted(self, db: Session) -> bool:
        circuit = self.repository.get(db, scope=SCOPE)
        return circuit is not None and circuit.status == "halted"

    def assert_not_halted(self, db: Session) -> None:
        circuit = self.repository.get(db, scope=SCOPE)
        if circuit is not None and circuit.status == "halted":
            raise TradingHalted(circuit.halt_reason or "unknown")

    def get(self, db: Session) -> TradingCircuitRead:
        return _to_read(self._get_or_create(db))

    def halt(
        self,
        db: Session,
        *,
        reason: str,
        actor: str,
        idempotency_key: str,
    ) -> TradingCircuitRead:
        if reason not in {"manual", "daily_loss_limit"}:
            raise ValueError("reason must be manual or daily_loss_limit")
        request_hash = hash_payload({"reason": reason, "actor": actor})
        circuit = self._get_or_create(db)
        if circuit.status == "halted":
            if circuit.halt_idempotency_key == idempotency_key:
                if circuit.halt_request_hash != request_hash:
                    raise TradingCircuitConflict(
                        "halt idempotency key was reused with a different request"
                    )
                return _to_read(circuit)
            raise TradingCircuitConflict("trading circuit is already halted")
        now = datetime.now(UTC)
        circuit.status = "halted"
        circuit.halt_reason = reason
        circuit.halted_at = now
        circuit.halted_by = actor
        circuit.cleared_at = None
        circuit.cleared_by = None
        circuit.clear_idempotency_key = None
        circuit.clear_request_hash = None
        circuit.halt_idempotency_key = idempotency_key
        circuit.halt_request_hash = request_hash
        circuit.code_version = settings.app_code_version
        db.flush()
        return _to_read(circuit)

    def clear(
        self,
        db: Session,
        *,
        actor: str,
        idempotency_key: str,
    ) -> TradingCircuitRead:
        request_hash = hash_payload({"actor": actor})
        circuit = self._get_or_create(db)
        if circuit.status == "armed":
            if circuit.clear_idempotency_key == idempotency_key:
                if circuit.clear_request_hash != request_hash:
                    raise TradingCircuitConflict(
                        "clear idempotency key was reused with a different request"
                    )
                return _to_read(circuit)
            raise TradingCircuitConflict("trading circuit is not halted")
        now = datetime.now(UTC)
        circuit.status = "armed"
        circuit.halt_reason = None
        circuit.halted_at = None
        circuit.halted_by = None
        circuit.halt_idempotency_key = None
        circuit.halt_request_hash = None
        circuit.cleared_at = now
        circuit.cleared_by = actor
        circuit.clear_idempotency_key = idempotency_key
        circuit.clear_request_hash = request_hash
        circuit.code_version = settings.app_code_version
        db.flush()
        return _to_read(circuit)

    def configure(
        self,
        db: Session,
        *,
        daily_loss_ratio_limit: Decimal,
        actor: str,
    ) -> TradingCircuitRead:
        limit = Decimal(daily_loss_ratio_limit)
        if not limit.is_finite() or not 0 < limit <= 1:
            raise ValueError("daily_loss_ratio_limit must be in (0, 1]")
        circuit = self._get_or_create(db)
        if circuit.status == "halted":
            raise TradingCircuitConflict("cannot reconfigure while the circuit is halted")
        circuit.daily_loss_ratio_limit = limit
        circuit.cleared_by = actor
        circuit.code_version = settings.app_code_version
        db.flush()
        return _to_read(circuit)

    def check_daily_loss(
        self,
        db: Session,
        *,
        prior_equity: Decimal,
        current_equity: Decimal,
        valuation_date: date,
        account_id: int | None = None,
    ) -> bool:
        """Halt automatically when a single-day loss breaches the configured limit.

        ``prior_equity`` and ``current_equity`` are the account's total equity on
        the previous and current valuation day. The single-day loss ratio is
        ``1 - current / prior``; when it reaches ``daily_loss_ratio_limit`` the
        circuit halts with reason ``daily_loss_limit``. The idempotency key is
        derived deterministically from ``valuation_date`` so a repeat call on the
        same day replays rather than conflicts. Returns ``True`` only when this
        call transitioned the circuit from armed to halted.
        """
        circuit = self._get_or_create(db)
        if circuit.status == "halted":
            return False
        prior = Decimal(prior_equity)
        current = Decimal(current_equity)
        if prior <= 0:
            return False
        if prior - current < prior * Decimal(circuit.daily_loss_ratio_limit):
            return False
        scope = "" if account_id is None else f"{account_id}:"
        self.halt(
            db,
            reason="daily_loss_limit",
            actor="daily_loss_monitor",
            idempotency_key=f"daily_loss:{scope}{valuation_date.isoformat()}",
        )
        return True

    def _get_or_create(self, db: Session):
        circuit = self.repository.get(db, scope=SCOPE)
        if circuit is not None:
            return circuit
        now = datetime.now(UTC)
        values = {
            "scope": SCOPE,
            "status": "armed",
            "halt_reason": None,
            "daily_loss_ratio_limit": DEFAULT_DAILY_LOSS_RATIO_LIMIT,
            "halted_at": None,
            "cleared_at": now,
            "halted_by": None,
            "cleared_by": "system",
            "halt_idempotency_key": None,
            "halt_request_hash": None,
            "clear_idempotency_key": None,
            "clear_request_hash": None,
            "code_version": settings.app_code_version,
        }
        try:
            with idempotent_write(db):
                circuit = self.repository.save(db, values=values)
        except IntegrityError:
            db.rollback()
            circuit = self.repository.get(db, scope=SCOPE)
            if circuit is None:
                raise TradingCircuitConflict("failed to initialise trading circuit") from None
        return circuit
