"""Broker adapter layer: live gate plus real-broker skeletons.

The factory :func:`build_live_adapter` refuses to build a live adapter when the
venue is unknown or the live gate is closed, so the system keeps running in
simulated mode when no broker is configured (P6 requirement).
"""

from app.trade.adapters.base import LiveBrokerAdapter, LiveBrokerUnavailable
from app.trade.adapters.easytrader import EasytraderBrokerAdapter
from app.trade.adapters.live_gate import (
    LiveTradingDisabled,
    LiveTradingGate,
    LiveTradingNotConfirmed,
)
from app.trade.adapters.ptrade import PTradeBrokerAdapter
from app.trade.adapters.qmt import QmtBrokerAdapter

__all__ = [
    "EasytraderBrokerAdapter",
    "LiveBrokerAdapter",
    "LiveBrokerUnavailable",
    "LiveTradingDisabled",
    "LiveTradingGate",
    "LiveTradingNotConfirmed",
    "PTradeBrokerAdapter",
    "QmtBrokerAdapter",
    "build_live_adapter",
]

_ADAPTERS = {
    "qmt": QmtBrokerAdapter,
    "ptrade": PTradeBrokerAdapter,
    "easytrader": EasytraderBrokerAdapter,
}


def build_live_adapter(venue: str, **kwargs) -> LiveBrokerAdapter:
    """Build a live adapter for ``venue``, refusing unknown or disabled venues.

    Raises ``ValueError`` for an unknown venue and ``LiveTradingDisabled`` when
    live trading is not enabled, so callers fail closed rather than silently
    falling back to a simulated fill.
    """
    adapter_cls = _ADAPTERS.get(venue)
    if adapter_cls is None:
        raise ValueError(f"unknown live venue: {venue!r}")
    gate = kwargs.pop("gate", None) or LiveTradingGate()
    gate.assert_live_enabled()
    return adapter_cls(gate=gate, **kwargs)
