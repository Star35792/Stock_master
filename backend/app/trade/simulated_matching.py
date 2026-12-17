"""Deterministic simulated matching for the OMS.

A pure function that decides whether a limit order fills against a trusted daily
bar. It reuses :class:`AShareTradabilityPolicy` so simulated fills agree with the
existing paper-execution tradability semantics (suspended / limit-up / limit-down).

Rules (fail-closed, deterministic):
* no bar -> rejected;
* suspended -> rejected;
* buy when the open has hit limit-up -> rejected;
* sell when the open has hit limit-down -> rejected;
* buy whose limit price is below the open, or sell whose limit price is above the
  open, -> rejected (limit price never reached);
* otherwise fills at the open price, capped by ``max_fill_quantity`` when given
  (T+1 sellable quantity or a participation/liquidity cap), yielding
  ``partial_filled`` when the cap binds.
"""

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from app.backtest.tradability import AShareTradabilityPolicy
from app.trade.broker import BrokerOrderRequest

MATCH_STATUS_FILLED = "filled"
MATCH_STATUS_PARTIAL_FILLED = "partial_filled"
MATCH_STATUS_REJECTED = "rejected"


@dataclass(frozen=True)
class MatchResult:
    status: str
    fill_quantity: int
    fill_price: Decimal
    reason: str | None = None


def match_order(
    order: BrokerOrderRequest,
    bar,
    *,
    tradability_policy: AShareTradabilityPolicy | None = None,
    max_fill_quantity: int | None = None,
) -> MatchResult:
    """Match ``order`` against ``bar`` and return a deterministic result.

    ``max_fill_quantity`` is the largest quantity this order may fill (T+1
    sellable quantity for a sell, or a participation/liquidity cap for a buy).
    When it is zero or negative the order cannot fill at all.
    """
    policy = tradability_policy or AShareTradabilityPolicy()
    if order.side not in {"buy", "sell"}:
        raise ValueError("side must be buy or sell")
    if order.quantity <= 0:
        raise ValueError("quantity must be positive")

    if bar is None:
        return MatchResult(
            status=MATCH_STATUS_REJECTED,
            fill_quantity=0,
            fill_price=Decimal(),
            reason="no_market_data",
        )

    tradability = policy.check(bar)
    if order.side == "buy" and not tradability.can_buy:
        reason = "suspended" if not tradability.can_sell else "buy_limit_up_blocked"
        return MatchResult(
            status=MATCH_STATUS_REJECTED,
            fill_quantity=0,
            fill_price=Decimal(),
            reason=reason,
        )
    if order.side == "sell" and not tradability.can_sell:
        reason = "suspended" if not tradability.can_buy else "sell_limit_down_blocked"
        return MatchResult(
            status=MATCH_STATUS_REJECTED,
            fill_quantity=0,
            fill_price=Decimal(),
            reason=reason,
        )

    open_price = getattr(bar, "open", None)
    if open_price is None or open_price <= 0:
        return MatchResult(
            status=MATCH_STATUS_REJECTED,
            fill_quantity=0,
            fill_price=Decimal(),
            reason="no_open_price",
        )

    limit_price = order.reference_price
    if order.side == "buy" and limit_price < open_price:
        return MatchResult(
            status=MATCH_STATUS_REJECTED,
            fill_quantity=0,
            fill_price=Decimal(),
            reason="limit_price_not_reached",
        )
    if order.side == "sell" and limit_price > open_price:
        return MatchResult(
            status=MATCH_STATUS_REJECTED,
            fill_quantity=0,
            fill_price=Decimal(),
            reason="limit_price_not_reached",
        )

    fill_price = Decimal(open_price).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    fill_quantity = order.quantity
    status = MATCH_STATUS_FILLED
    if max_fill_quantity is not None:
        if max_fill_quantity <= 0:
            return MatchResult(
                status=MATCH_STATUS_REJECTED,
                fill_quantity=0,
                fill_price=Decimal(),
                reason="insufficient_available",
            )
        if max_fill_quantity < order.quantity:
            fill_quantity = max_fill_quantity
            status = MATCH_STATUS_PARTIAL_FILLED
    return MatchResult(
        status=status,
        fill_quantity=fill_quantity,
        fill_price=fill_price,
    )
