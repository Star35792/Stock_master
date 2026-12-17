from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from app.trade import BrokerOrderRequest
from app.trade.simulated_matching import match_order

TRADE_DATE = date(2026, 7, 17)


def _bar(
    *,
    open_price: Decimal = Decimal("10"),
    limit_up: Decimal | None = None,
    limit_down: Decimal | None = None,
    is_suspended: bool = False,
) -> SimpleNamespace:
    return SimpleNamespace(
        open=open_price,
        high=open_price,
        low=open_price,
        close=open_price,
        pre_close=open_price,
        limit_up=limit_up,
        limit_down=limit_down,
        is_suspended=is_suspended,
        special_treatment_status=None,
    )


def _order(side: str = "buy", price: Decimal = Decimal("10"), quantity: int = 100):
    return BrokerOrderRequest(
        symbol="AAA",
        side=side,
        quantity=quantity,
        reference_price=price,
        trade_date=TRADE_DATE,
    )


def test_no_bar_rejects() -> None:
    result = match_order(_order(), None)
    assert result.status == "rejected" and result.reason == "no_market_data"
    assert result.fill_quantity == 0


def test_suspended_rejects_both_sides() -> None:
    bar = _bar(is_suspended=True)
    assert match_order(_order("buy"), bar).reason == "suspended"
    assert match_order(_order("sell"), bar).reason == "suspended"


def test_buy_limit_up_rejects() -> None:
    bar = _bar(open_price=Decimal("11"), limit_up=Decimal("11"))
    result = match_order(_order("buy", price=Decimal("11")), bar)
    assert result.status == "rejected" and result.reason == "buy_limit_up_blocked"


def test_sell_limit_down_rejects() -> None:
    bar = _bar(open_price=Decimal("9"), limit_down=Decimal("9"))
    result = match_order(_order("sell", price=Decimal("9")), bar)
    assert result.status == "rejected" and result.reason == "sell_limit_down_blocked"


def test_buy_limit_below_open_rejects() -> None:
    result = match_order(_order("buy", price=Decimal("9.9")), _bar(open_price=Decimal("10")))
    assert result.status == "rejected" and result.reason == "limit_price_not_reached"


def test_sell_limit_above_open_rejects() -> None:
    result = match_order(_order("sell", price=Decimal("10.1")), _bar(open_price=Decimal("10")))
    assert result.status == "rejected" and result.reason == "limit_price_not_reached"


def test_fill_at_open_price() -> None:
    result = match_order(_order("buy", price=Decimal("10.5")), _bar(open_price=Decimal("10")))
    assert result.status == "filled"
    assert result.fill_quantity == 100
    assert result.fill_price == Decimal("10.000000")


def test_partial_fill_when_cap_binds() -> None:
    result = match_order(
        _order("buy", quantity=100),
        _bar(),
        max_fill_quantity=40,
    )
    assert result.status == "partial_filled"
    assert result.fill_quantity == 40


def test_full_fill_when_cap_not_binding() -> None:
    result = match_order(
        _order("buy", quantity=100),
        _bar(),
        max_fill_quantity=150,
    )
    assert result.status == "filled" and result.fill_quantity == 100


def test_zero_cap_rejects() -> None:
    result = match_order(_order("sell", quantity=100), _bar(), max_fill_quantity=0)
    assert result.status == "rejected" and result.reason == "insufficient_available"
