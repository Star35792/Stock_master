"""Hundsun PTrade adapter.

PTrade is exposed through the broker's terminal HTTP API, not a pip-installable
SDK, so this adapter requires an explicit ``base_url``. It is a skeleton: the
live gate and endpoint presence are checked, but real order placement needs a
logged-in PTrade terminal and credentials, which are not available here.
"""

from app.trade.adapters.base import LiveBrokerAdapter, LiveBrokerUnavailable
from app.trade.broker import (
    BrokerCancelRequest,
    BrokerCancelResult,
    BrokerCash,
    BrokerFill,
    BrokerOrderRequest,
    BrokerPosition,
)


class PTradeBrokerAdapter(LiveBrokerAdapter):
    venue = "ptrade"

    def __init__(self, *, gate=None, base_url: str | None = None) -> None:
        super().__init__(gate=gate)
        self._base_url = base_url

    def _connect(self) -> None:
        if not self._base_url:
            raise LiveBrokerUnavailable(
                "PTrade adapter requires a base_url to reach the broker terminal"
            )

    def _place_order(self, order: BrokerOrderRequest) -> BrokerFill:
        raise LiveBrokerUnavailable("PTrade live order placement is not wired in this build")

    def _cancel_order(self, request: BrokerCancelRequest) -> BrokerCancelResult:
        raise LiveBrokerUnavailable("PTrade live order cancellation is not wired in this build")

    def _fetch_positions(self) -> list[BrokerPosition]:
        raise LiveBrokerUnavailable("PTrade position query is not wired in this build")

    def _fetch_cash(self) -> BrokerCash:
        raise LiveBrokerUnavailable("PTrade cash query is not wired in this build")
