from datetime import date
from decimal import Decimal

import pytest

from app.trade import BrokerOrderRequest
from app.trade.adapters import (
    LiveBrokerUnavailable,
    LiveTradingDisabled,
    LiveTradingGate,
    LiveTradingNotConfirmed,
    PTradeBrokerAdapter,
    QmtBrokerAdapter,
    build_live_adapter,
)

TRADE_DATE = date(2026, 7, 17)


def _order() -> BrokerOrderRequest:
    return BrokerOrderRequest(
        symbol="AAA",
        side="buy",
        quantity=100,
        reference_price=Decimal("10"),
        trade_date=TRADE_DATE,
    )


# --- LiveTradingGate ---


def test_gate_disabled_raises() -> None:
    gate = LiveTradingGate(live_enabled=False)
    with pytest.raises(LiveTradingDisabled):
        gate.assert_live_enabled()


def test_gate_enabled_passes() -> None:
    LiveTradingGate(live_enabled=True).assert_live_enabled()


def test_gate_requires_confirmation() -> None:
    gate = LiveTradingGate(live_enabled=True, required_confirmation="CONFIRM")
    with pytest.raises(LiveTradingNotConfirmed):
        gate.assert_confirmed("execute", None)
    with pytest.raises(LiveTradingNotConfirmed):
        gate.assert_confirmed("execute", "wrong")
    gate.assert_confirmed("execute", "CONFIRM")


# --- build_live_adapter ---


def test_build_adapter_unknown_venue() -> None:
    with pytest.raises(ValueError):
        build_live_adapter("bogus", gate=LiveTradingGate(live_enabled=True))


def test_build_adapter_disabled_raises() -> None:
    with pytest.raises(LiveTradingDisabled):
        build_live_adapter("qmt", gate=LiveTradingGate(live_enabled=False))


def test_build_adapter_enabled_returns_adapter() -> None:
    adapter = build_live_adapter("qmt", gate=LiveTradingGate(live_enabled=True))
    assert adapter.venue == "qmt"
    adapter = build_live_adapter("ptrade", gate=LiveTradingGate(live_enabled=True))
    assert adapter.venue == "ptrade"
    adapter = build_live_adapter("easytrader", gate=LiveTradingGate(live_enabled=True))
    assert adapter.venue == "easytrader"


# --- adapter live gate enforcement ---


def test_live_execute_disabled_raises() -> None:
    adapter = QmtBrokerAdapter(gate=LiveTradingGate(live_enabled=False))
    with pytest.raises(LiveTradingDisabled):
        adapter.execute(_order(), confirmation="CONFIRM")


def test_live_execute_without_confirmation_raises() -> None:
    adapter = QmtBrokerAdapter(gate=LiveTradingGate(live_enabled=True))
    with pytest.raises(LiveTradingNotConfirmed):
        adapter.execute(_order())


def test_live_execute_unavailable_when_sdk_missing() -> None:
    adapter = QmtBrokerAdapter(
        gate=LiveTradingGate(live_enabled=True),
        account_id="funded-account",
    )
    # Either the SDK import fails or (if installed) order placement is not
    # wired; both surface as LiveBrokerUnavailable, never a silent simulated fill.
    with pytest.raises(LiveBrokerUnavailable):
        adapter.execute(_order(), confirmation="CONFIRM")


def test_ptrade_requires_base_url() -> None:
    adapter = PTradeBrokerAdapter(gate=LiveTradingGate(live_enabled=True))
    with pytest.raises(LiveBrokerUnavailable):
        adapter.get_positions()


def test_live_query_disabled_raises() -> None:
    adapter = QmtBrokerAdapter(gate=LiveTradingGate(live_enabled=False))
    with pytest.raises(LiveTradingDisabled):
        adapter.get_positions()
    with pytest.raises(LiveTradingDisabled):
        adapter.get_cash()
