from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.services.paper_ledger_audit import PaperLedgerAuditService

NOW = datetime(2026, 7, 21, tzinfo=UTC)


class FakeLedgerAuditRepository:
    def __init__(self, facts) -> None:
        self.facts = facts

    def get_facts(self, db, *, account_id: int):
        if self.facts.account is None or self.facts.account.id != account_id:
            return None
        return self.facts


def _consistent_buy_facts():
    return SimpleNamespace(
        account=SimpleNamespace(
            id=1,
            name="本地模拟账户",
            cash_balance=Decimal("799.9400"),
        ),
        orders=[
            SimpleNamespace(
                id=11,
                account_id=1,
                execution_batch_id=21,
                execution_index=0,
                plan_id=7,
                check_id=8,
                risk_check_order_id=9,
                trade_date=NOW.date(),
                symbol="600000.SH",
                side="buy",
                order_quantity=2,
                status="filled",
            )
        ],
        fills=[
            SimpleNamespace(
                id=31,
                order_id=11,
                account_id=1,
                trade_date=NOW.date(),
                symbol="600000.SH",
                side="buy",
                quantity=2,
                price=Decimal("100.000000"),
                commission=Decimal("0.060000"),
            )
        ],
        positions=[
            SimpleNamespace(
                symbol="600000.SH",
                quantity=2,
                average_cost=Decimal("100.030000"),
            )
        ],
        completed_batches=[
            SimpleNamespace(
                id=21,
                plan_id=7,
                risk_check_id=8,
                order_count=1,
                cash_before=Decimal("1000.0000"),
                cash_after=Decimal("799.9400"),
                fill_count=1,
                total_commission=Decimal("0.060000"),
                completed_at=NOW,
            )
        ],
    )


def test_audit_rebuilds_consistent_cash_and_position_from_fills() -> None:
    service = PaperLedgerAuditService(
        repository=FakeLedgerAuditRepository(_consistent_buy_facts())
    )

    result = service.audit_account(object(), account_id=1)

    assert result.status == "consistent"
    assert result.actual_cash_balance == Decimal("799.9400")
    assert result.expected_cash_balance == Decimal("799.9400")
    assert result.cash_difference == Decimal("0.0000")
    assert result.positions[0].expected_quantity == 2
    assert result.positions[0].actual_quantity == 2
    assert result.positions[0].expected_average_cost == Decimal("100.030000")
    assert result.positions[0].consistent is True
    assert result.issues == []
    assert result.read_only is True
    assert result.auto_repair_performed is False


def test_audit_rejects_fill_that_does_not_match_its_order() -> None:
    facts = _consistent_buy_facts()
    facts.fills[0].symbol = "000001.SZ"
    facts.positions[0].symbol = "000001.SZ"
    service = PaperLedgerAuditService(repository=FakeLedgerAuditRepository(facts))

    result = service.audit_account(object(), account_id=1)

    assert result.status == "inconsistent"
    assert [issue.code for issue in result.issues] == ["fill_order_mismatch"]
    assert result.issues[0].order_id == 11
    assert result.issues[0].fill_id == 31


def test_audit_reports_cash_and_position_differences_without_repairing() -> None:
    facts = _consistent_buy_facts()
    facts.account.cash_balance = Decimal("800.0000")
    facts.positions[0].quantity = 1
    service = PaperLedgerAuditService(repository=FakeLedgerAuditRepository(facts))

    result = service.audit_account(object(), account_id=1)

    assert result.status == "inconsistent"
    assert result.cash_difference == Decimal("0.0600")
    assert result.positions[0].quantity_difference == -1
    assert {issue.code for issue in result.issues} == {
        "account_cash_mismatch",
        "position_state_mismatch",
    }
    assert facts.account.cash_balance == Decimal("800.0000")
    assert facts.positions[0].quantity == 1
    assert result.auto_repair_performed is False


@pytest.mark.parametrize(
    "attribute,value,code",
    [
        ("trade_date", NOW.date().replace(day=20), "fill_order_mismatch"),
        ("plan_id", 77, "order_execution_batch_mismatch"),
        ("check_id", 88, "order_execution_batch_mismatch"),
        ("risk_check_order_id", None, "order_execution_batch_mismatch"),
        ("execution_batch_id", 999, "order_execution_batch_mismatch"),
        ("execution_batch_id", None, "order_execution_batch_mismatch"),
        ("execution_index", None, "execution_batch_order_sequence_mismatch"),
        ("execution_index", 1, "execution_batch_order_sequence_mismatch"),
    ],
)
def test_audit_rejects_wrong_batch_links_even_when_cash_matches(attribute, value, code):
    facts = _consistent_buy_facts()
    setattr(facts.orders[0], attribute, value)
    report = PaperLedgerAuditService.audit_facts(facts)
    assert report.status == "inconsistent"
    assert code in {issue.code for issue in report.issues}


def test_standalone_historical_fill_is_unverifiable_and_keeps_its_position():
    facts = _consistent_buy_facts()
    order = facts.orders[0]
    order.execution_batch_id = order.execution_index = order.risk_check_order_id = None
    facts.completed_batches = []
    report = PaperLedgerAuditService.audit_facts(facts)
    assert report.status == "unverifiable"
    assert report.unlinked_fill_count == 1
    assert report.positions[0].consistent
    assert {issue.code for issue in report.issues} == {
        "cash_history_unverifiable", "fills_without_execution_batch",
    }


def test_cash_reconciliation_groups_history_once_and_rounds_each_fill():
    class CountedFills(list):
        scans = 0

        def __iter__(self):
            self.scans += 1
            return super().__iter__()

    facts = _consistent_buy_facts()
    order, fill, batch = facts.orders.pop(), facts.fills.pop(), facts.completed_batches.pop()
    facts.fills = CountedFills()
    cash = Decimal("1000.0000")
    for i in range(20):
        before = cash
        for index in range(2):
            order_id = 2 * i + index
            facts.orders.append(SimpleNamespace(**{
                **vars(order), "id": order_id, "execution_batch_id": i + 1,
                "execution_index": index, "risk_check_order_id": order_id,
            }))
            facts.fills.append(SimpleNamespace(**{
                **vars(fill), "id": order_id, "order_id": order_id,
                "price": Decimal("1"), "commission": Decimal("0.000049"),
            }))
            cash -= Decimal("2.0000")
        facts.completed_batches.append(SimpleNamespace(**{
            **vars(batch), "id": i + 1, "cash_before": before, "cash_after": cash,
            "order_count": 2, "fill_count": 2, "total_commission": Decimal("0.000098"),
        }))
    facts.positions[0].quantity = 80
    facts.positions[0].average_cost = Decimal("1.000025")
    facts.account.cash_balance = cash
    report = PaperLedgerAuditService.audit_facts(facts)
    assert report.status == "consistent"
    assert report.expected_cash_balance == Decimal("920.0000")
    assert facts.fills.scans <= 3


def test_audit_marks_cash_unverifiable_without_completed_batch() -> None:
    facts = SimpleNamespace(
        account=SimpleNamespace(
            id=1,
            name="空白模拟账户",
            cash_balance=Decimal("1000.0000"),
        ),
        orders=[],
        fills=[],
        positions=[],
        completed_batches=[],
    )
    service = PaperLedgerAuditService(repository=FakeLedgerAuditRepository(facts))

    result = service.audit_account(object(), account_id=1)

    assert result.status == "unverifiable"
    assert result.expected_cash_balance is None
    assert result.cash_difference is None
    assert [issue.code for issue in result.issues] == ["cash_history_unverifiable"]


def test_audit_reports_negative_position_sequence_without_crashing() -> None:
    facts = _consistent_buy_facts()
    facts.orders = [
        SimpleNamespace(
            id=11,
            account_id=1,
            execution_batch_id=None,
            execution_index=None,
            risk_check_order_id=None,
            trade_date=NOW.date(),
            symbol="600000.SH",
            side="sell",
            order_quantity=2,
            status="filled",
        ),
        SimpleNamespace(
            id=12,
            account_id=1,
            execution_batch_id=None,
            execution_index=None,
            risk_check_order_id=None,
            trade_date=NOW.date(),
            symbol="600000.SH",
            side="buy",
            order_quantity=2,
            status="filled",
        ),
    ]
    facts.fills = [
        SimpleNamespace(
            id=31,
            order_id=11,
            account_id=1,
            trade_date=NOW.date(),
            symbol="600000.SH",
            side="sell",
            quantity=2,
            price=Decimal("100"),
            commission=Decimal("0"),
        ),
        SimpleNamespace(
            id=32,
            order_id=12,
            account_id=1,
            trade_date=NOW.date(),
            symbol="600000.SH",
            side="buy",
            quantity=2,
            price=Decimal("100"),
            commission=Decimal("0"),
        ),
    ]
    facts.positions = []
    facts.completed_batches = []
    facts.account.cash_balance = Decimal("1000")
    service = PaperLedgerAuditService(repository=FakeLedgerAuditRepository(facts))

    result = service.audit_account(object(), account_id=1)

    assert result.status == "inconsistent"
    assert "negative_rebuilt_position" in {issue.code for issue in result.issues}
    assert result.positions[0].expected_quantity == 0
