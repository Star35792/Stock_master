from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.services.paper_approval import PaperExecutionApprovalService
from app.services.paper_execution import PaperExecutionService
from app.services.snapshot_hashes import hash_payload
from app.services.trading_circuit import (
    TradingCircuitConflict,
    TradingCircuitService,
    TradingHalted,
)


class FakeSession:
    def flush(self):
        return None

    def rollback(self):
        return None


def _circuit(**overrides):
    fields = dict(
        id=1,
        scope="global",
        status="armed",
        halt_reason=None,
        daily_loss_ratio_limit=Decimal("0.02"),
        halted_at=None,
        cleared_at=datetime.now(UTC),
        halted_by=None,
        cleared_by="system",
        halt_idempotency_key=None,
        halt_request_hash=None,
        clear_idempotency_key=None,
        clear_request_hash=None,
        code_version="test",
    )
    fields.update(overrides)
    return SimpleNamespace(**fields)


class FakeCircuitRepository:
    def __init__(self, circuit=None) -> None:
        self.circuit = circuit

    def get(self, db, *, scope: str = "global"):
        return self.circuit

    def save(self, db, *, values: dict):
        circuit = _circuit(**values)
        self.circuit = circuit
        return circuit


def _service(circuit=None) -> TradingCircuitService:
    return TradingCircuitService(repository=FakeCircuitRepository(circuit))


def _halt_request_hash(reason: str, actor: str) -> str:
    return hash_payload({"reason": reason, "actor": actor})


def test_is_halted_false_without_row_or_armed():
    assert _service(None).is_halted(FakeSession()) is False
    assert _service(_circuit()).is_halted(FakeSession()) is False


def test_is_halted_true_when_halted():
    assert _service(_circuit(status="halted", halt_reason="manual")).is_halted(
        FakeSession()
    ) is True


def test_assert_not_halted_raises_when_halted():
    svc = _service(_circuit(status="halted", halt_reason="manual"))
    with pytest.raises(TradingHalted, match="manual"):
        svc.assert_not_halted(FakeSession())


def test_assert_not_halted_passes_when_armed():
    _service(_circuit()).assert_not_halted(FakeSession())


def test_halt_transitions_to_halted():
    repo = FakeCircuitRepository()
    svc = TradingCircuitService(repository=repo)
    out = svc.halt(FakeSession(), reason="manual", actor="op", idempotency_key="k1")
    assert out.status == "halted" and out.halt_reason == "manual"
    assert repo.circuit.status == "halted"
    assert repo.circuit.halted_by == "op"


def test_halt_replays_same_idempotency_key():
    svc = _service(
        _circuit(
            status="halted",
            halt_reason="manual",
            halt_idempotency_key="k1",
            halt_request_hash=_halt_request_hash("manual", "op"),
        )
    )
    out = svc.halt(FakeSession(), reason="manual", actor="op", idempotency_key="k1")
    assert out.status == "halted"


def test_halt_conflicts_on_different_key():
    svc = _service(
        _circuit(
            status="halted",
            halt_reason="manual",
            halt_idempotency_key="k1",
            halt_request_hash=_halt_request_hash("manual", "op"),
        )
    )
    with pytest.raises(TradingCircuitConflict):
        svc.halt(FakeSession(), reason="manual", actor="op", idempotency_key="k2")


def test_halt_rejects_invalid_reason():
    with pytest.raises(ValueError):
        _service(_circuit()).halt(FakeSession(), reason="bogus", actor="op", idempotency_key="k")


def test_clear_transitions_to_armed():
    svc = _service(_circuit(status="halted", halt_reason="manual"))
    out = svc.clear(FakeSession(), actor="op", idempotency_key="k")
    assert out.status == "armed" and out.halt_reason is None


def test_clear_conflicts_when_not_halted():
    with pytest.raises(TradingCircuitConflict):
        _service(_circuit()).clear(FakeSession(), actor="op", idempotency_key="k")


def test_daily_loss_halt_when_breach():
    repo = FakeCircuitRepository(_circuit(daily_loss_ratio_limit=Decimal("0.02")))
    svc = TradingCircuitService(repository=repo)
    halted = svc.check_daily_loss(
        FakeSession(),
        prior_equity=Decimal("100"),
        current_equity=Decimal("97"),
        valuation_date=date(2026, 7, 21),
    )
    assert halted is True
    assert repo.circuit.status == "halted"
    assert repo.circuit.halt_reason == "daily_loss_limit"


def test_daily_loss_no_halt_when_within():
    repo = FakeCircuitRepository(_circuit(daily_loss_ratio_limit=Decimal("0.02")))
    svc = TradingCircuitService(repository=repo)
    halted = svc.check_daily_loss(
        FakeSession(),
        prior_equity=Decimal("100"),
        current_equity=Decimal("99"),
        valuation_date=date(2026, 7, 21),
    )
    assert halted is False and repo.circuit.status == "armed"


def test_daily_loss_no_halt_when_already_halted():
    svc = _service(_circuit(status="halted", halt_reason="manual"))
    halted = svc.check_daily_loss(
        FakeSession(),
        prior_equity=Decimal("100"),
        current_equity=Decimal("50"),
        valuation_date=date(2026, 7, 21),
    )
    assert halted is False


def test_configure_updates_threshold():
    repo = FakeCircuitRepository(_circuit())
    svc = TradingCircuitService(repository=repo)
    out = svc.configure(FakeSession(), daily_loss_ratio_limit=Decimal("0.05"), actor="op")
    assert out.daily_loss_ratio_limit == Decimal("0.05")


def test_configure_rejects_while_halted():
    with pytest.raises(TradingCircuitConflict):
        _service(_circuit(status="halted", halt_reason="manual")).configure(
            FakeSession(), daily_loss_ratio_limit=Decimal("0.05"), actor="op"
        )


def test_configure_rejects_invalid_limit():
    for bad in (Decimal("0"), Decimal("-0.1"), Decimal("1.1")):
        with pytest.raises(ValueError):
            _service(_circuit()).configure(
                FakeSession(), daily_loss_ratio_limit=bad, actor="op"
            )


def _halted_circuit_service() -> TradingCircuitService:
    halted = _circuit(status="halted", halt_reason="manual", halted_at=datetime.now(UTC))
    return TradingCircuitService(repository=FakeCircuitRepository(halted))


def test_approval_create_rejects_when_circuit_halted():
    class Repo:
        def get_by_idempotency_key(self, db, *, idempotency_key: str):
            return None

    service = PaperExecutionApprovalService(
        repository=Repo(),
        circuit_service=_halted_circuit_service(),
    )
    with pytest.raises(TradingHalted, match="manual"):
        service.create(
            FakeSession(),
            risk_check_id=1,
            expected_evaluation_hash="x",
            confirmation_phrase="CONFIRM PAPER EXECUTION 1",
            idempotency_key="k",
        )


def test_execution_rejects_when_circuit_halted():
    class Repo:
        def get_by_idempotency_key(self, db, *, idempotency_key: str):
            return None

    service = PaperExecutionService(
        execution_repository=Repo(),
        circuit_service=_halted_circuit_service(),
    )
    with pytest.raises(TradingHalted, match="manual"):
        service.execute(
            FakeSession(),
            approval_id=1,
            expected_approval_hash="x",
            idempotency_key="k",
        )
