"""easytrader adapter.

easytrader drives a desktop broker client (e.g. 同花顺/通达信) via GUI
automation, so it has no stable programmatic API and is the weakest stability
option. This adapter is a skeleton: the SDK import and live gate are checked, but
real order placement is not wired in this build.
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


class EasytraderBrokerAdapter(LiveBrokerAdapter):
    venue = "easytrader"

    def _connect(self) -> None:
        try:
            import easytrader  # noqa: F401
        except ImportError as exc:
            raise LiveBrokerUnavailable(
                "easytrader package is not installed; easytrader adapter unavailable"
            ) from exc

    def _place_order(self, order: BrokerOrderRequest) -> BrokerFill:
        raise LiveBrokerUnavailable(
            "easytrader live order placement is not wired in this build"
        )

    def _cancel_order(self, request: BrokerCancelRequest) -> BrokerCancelResult:
        raise LiveBrokerUnavailable(
            "easytrader live order cancellation is not wired in this build"
        )

    def _fetch_positions(self) -> list[BrokerPosition]:
        raise LiveBrokerUnavailable("easytrader position query is not wired in this build")

    def _fetch_cash(self) -> BrokerCash:
        raise LiveBrokerUnavailable("easytrader cash query is not wired in this build")
