"""Live trading gate: the single choke point for real-broker write operations.

Real orders stay off unless ``settings.trade_live_enabled`` is true, and every
individual live action must also carry an explicit operator confirmation. The
gate has no knowledge of brokers or accounts; adapters call it before any real
write.
"""

from app.config.settings import settings


class LiveTradingDisabled(RuntimeError):
    def __init__(self, message: str = "live trading is disabled") -> None:
        super().__init__(message)


class LiveTradingNotConfirmed(RuntimeError):
    def __init__(self, action: str) -> None:
        super().__init__(f"live action {action!r} requires explicit confirmation")
        self.action = action


class LiveTradingGate:
    """Guards every live-broker write.

    ``live_enabled`` overrides ``settings.trade_live_enabled`` for tests;
    ``required_confirmation`` is the phrase an operator must pass to
    :meth:`assert_confirmed` (defaults to the literal ``CONFIRM`` when enabled).
    """

    def __init__(
        self,
        *,
        live_enabled: bool | None = None,
        required_confirmation: str = "CONFIRM",
    ) -> None:
        self._live_enabled = (
            settings.trade_live_enabled if live_enabled is None else live_enabled
        )
        self._required_confirmation = required_confirmation

    @property
    def live_enabled(self) -> bool:
        return self._live_enabled

    def assert_live_enabled(self) -> None:
        if not self._live_enabled:
            raise LiveTradingDisabled(
                "live trading is disabled; set TRADE_LIVE_ENABLED and confirm each order"
            )

    def assert_confirmed(self, action: str, confirmation: str | None) -> None:
        """Require an explicit confirmation phrase for one live action."""
        self.assert_live_enabled()
        if confirmation != self._required_confirmation:
            raise LiveTradingNotConfirmed(action)
