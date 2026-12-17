"""Base class for real-broker adapters.

A live adapter implements the :class:`BrokerAdapter` five-method protocol but
routes every write through a :class:`LiveTradingGate`. SDK import is lazy so the
adapters can be imported without the vendor SDK installed; the first real call
raises :class:`LiveBrokerUnavailable` when the SDK is missing.
"""

from app.trade.adapters.live_gate import LiveTradingGate
from app.trade.broker import (
    BrokerCancelRequest,
    BrokerCancelResult,
    BrokerCash,
    BrokerFill,
    BrokerOrderRequest,
    BrokerPosition,
    FillCallback,
)


class LiveBrokerUnavailable(RuntimeError):
    def __init__(self, message: str) -> None:
        super().__init__(message)


class LiveBrokerAdapter:
    venue: str = "live"

    def __init__(self, *, gate: LiveTradingGate | None = None) -> None:
        self._gate = gate or LiveTradingGate()
        self._connected = False
        self._fill_callbacks: list[FillCallback] = []

    # -- subclasses implement these ------------------------------------
    def _connect(self) -> None:
        raise NotImplementedError

    def _place_order(self, order: BrokerOrderRequest) -> BrokerFill:
        raise NotImplementedError

    def _cancel_order(self, request: BrokerCancelRequest) -> BrokerCancelResult:
        raise NotImplementedError

    def _fetch_positions(self) -> list[BrokerPosition]:
        raise NotImplementedError

    def _fetch_cash(self) -> BrokerCash:
        raise NotImplementedError

    # -- public BrokerAdapter surface ----------------------------------
    def execute(
        self,
        order: BrokerOrderRequest,
        *,
        confirmation: str | None = None,
    ) -> BrokerFill:
        self._gate.assert_confirmed("execute_order", confirmation)
        self._ensure_connected()
        fill = self._place_order(order)
        self._notify_fill(fill)
        return fill

    def cancel(self, request: BrokerCancelRequest) -> BrokerCancelResult:
        self._gate.assert_live_enabled()
        self._ensure_connected()
        return self._cancel_order(request)

    def get_positions(self) -> list[BrokerPosition]:
        self._gate.assert_live_enabled()
        self._ensure_connected()
        return self._fetch_positions()

    def get_cash(self) -> BrokerCash:
        self._gate.assert_live_enabled()
        self._ensure_connected()
        return self._fetch_cash()

    def subscribe_fills(self, callback: FillCallback) -> None:
        self._fill_callbacks.append(callback)

    # -- internals -----------------------------------------------------
    def _ensure_connected(self) -> None:
        self._gate.assert_live_enabled()
        if not self._connected:
            self._connect()
            self._connected = True

    def _notify_fill(self, fill: BrokerFill) -> None:
        for callback in self._fill_callbacks:
            callback(fill)
