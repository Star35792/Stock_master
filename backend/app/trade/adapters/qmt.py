"""QMT / miniQMT adapter (``xtquant``).

The QMT client must be running locally with the ``xtquant`` Python SDK on the
path. This adapter is a skeleton: it checks the SDK and live gate, but placing a
real order requires the SDK and a logged-in QMT session, which are not available
here. Missing SDK surfaces as :class:`LiveBrokerUnavailable` (fail-loud, never a
silent simulated fill).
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


class QmtBrokerAdapter(LiveBrokerAdapter):
    venue = "qmt"

    def __init__(self, *, gate=None, account_id: str | None = None) -> None:
        super().__init__(gate=gate)
        self._account_id = account_id
        self._trader = None

    def _connect(self) -> None:
        try:
            import xtquant.xttrader as xttrader  # noqa: F401
        except ImportError as exc:
            raise LiveBrokerUnavailable(
                "xtquant SDK is not installed; QMT adapter unavailable"
            ) from exc
        # A real session also needs a running QMT client and a funded account.
        if not self._account_id:
            raise LiveBrokerUnavailable(
                "QMT adapter requires an account_id to place live orders"
            )

    def _place_order(self, order: BrokerOrderRequest) -> BrokerFill:
        raise LiveBrokerUnavailable("QMT live order placement is not wired in this build")

    def _cancel_order(self, request: BrokerCancelRequest) -> BrokerCancelResult:
        raise LiveBrokerUnavailable("QMT live order cancellation is not wired in this build")

    def _fetch_positions(self) -> list[BrokerPosition]:
        raise LiveBrokerUnavailable("QMT position query is not wired in this build")

    def _fetch_cash(self) -> BrokerCash:
        raise LiveBrokerUnavailable("QMT cash query is not wired in this build")
