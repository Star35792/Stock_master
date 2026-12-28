"""Contract checks for the opted-in account. Existing replay versions remain unchanged."""

import json
from dataclasses import replace
from datetime import date
from decimal import Decimal as D

import pytest

from app.backtest.cash_fees import Brokerage, CashCosts, rates, research_costs
from app.market.cash_trading import Auction, CashInstrument, quantity_rejection

STOCK = CashInstrument("600000.SH", "stock", "fixture/stock")
FUND = CashInstrument("512880.SH", "domestic_equity_etf", "fixture/equity")
SHENZHEN = replace(FUND, symbol="159915.SZ")
DAY = date(2026, 6, 30)


@pytest.mark.parametrize("symbol,kind", [
    ("688001.SH", "stock"), ("300001.SZ", "stock"), ("920018.BJ", "stock"),
    ("000300.SH", "stock"), ("001101.SZ", "stock"), ("600000.SH", "domestic_equity_etf"),
    ("600000.sh", "stock"), ("512880.SH", "stock"), ("512880.SH", "etf"),
    ("512880.SH", "bond_etf"), ("159915.SH", "domestic_equity_etf"),
])
def test_scope_requires_explicit_product_and_market(symbol, kind):
    with pytest.raises(ValueError):
        CashInstrument(symbol, kind, "classification")
    with pytest.raises(ValueError):
        replace(FUND, evidence=" ")


def test_lots_and_t_plus_one():
    for q in (1, True, 100.0, 0, -100, 105, 1_000_100):
        assert quantity_rejection("buy", q, held=0, sellable=0)
    assert quantity_rejection("buy", 100, held=0, sellable=0) is None
    for q in (30, 100, 130, 230):
        assert quantity_rejection("sell", q, held=330, sellable=230) is None
    for q in (5, 99, 101, 201, 250, 330):
        assert quantity_rejection("sell", q, held=330, sellable=230)
    with pytest.raises(ValueError):
        quantity_rejection("buy", 100, held=100, sellable=101)


def test_auction_refuses_quotes_and_orders_without_dated_evidence():
    def check(book, side="buy", limit=D("1.003"), signal=date(2026, 6, 29)):
        return book.rejection(
            signal=signal, side=side, quantity=100, held=100, sellable=100, limit=limit,
        )

    upper, lower = FUND.price_limits(D("1.005"), D("0.10"))
    assert (upper, lower) == (D("1.106"), D("0.905"))
    book = Auction(FUND, DAY, True, True, True, D("1.003"), upper, lower)
    assert check(book) is None
    assert check(book, signal=DAY) == "not_after_signal"
    assert check(book, limit=D("1.002")) == "above_limit"
    assert check(book, "sell", D("1.004")) == "below_limit"
    assert check(replace(book, buy_allowed=False)) == "buy_permission"
    assert check(replace(book, buy_allowed=False), "sell") is None
    assert check(replace(book, opening=upper), limit=upper) == "limit_up"
    assert check(replace(book, opening=lower), "sell", lower) == "limit_down"
    for args in (
        dict(trusted=False), dict(trading=False), dict(lower=None), dict(upper=None),
        dict(opening=None), dict(opening=D("1.111")), dict(opening=D("1.0015")),
    ):
        assert check(replace(book, **args))
    assert check(book, limit=D("2")) == "limit_outside_band"
    assert FUND.price_limits(D("1"), D("0.20")) == (D("1.2"), D("0.8"))
    assert STOCK.price_limits(D("0.03"), D("0.10")) == (D("0.04"), D("0.02"))
    with pytest.raises(ValueError):
        STOCK.price_limits(D("1.001"), D("0.10"))
    with pytest.raises(ValueError):
        STOCK.price_limits(D("10"), D("0.20"))


def test_equal_tickets_have_different_round_trip_costs_and_no_double_charging():
    model = research_costs(stress=False)
    for asset, price, qty, expected in (
        (STOCK, D("62.50"), 100, D("13.25")), (FUND, D("1.250"), 5000, D("10.00")),
    ):
        buy, sell = (model.quote(asset, DAY, side, price, qty) for side in ("buy", "sell"))
        assert buy.amount == sell.amount == D(6250)
        assert buy.fees + sell.fees == expected
        assert buy.commission == sell.commission == 5
        assert not buy.stamp_duty and not buy.exchange_fee and not sell.exchange_fee
        assert buy.impact == sell.impact == D("9.38")
        assert buy.cash_change + sell.cash_change == -expected - 2*buy.impact
        assert buy.fill_price == sell.fill_price == price
    assert model.quote(STOCK, DAY, "buy", D("50"), 1000).commission == D("7.50")
    alternate = replace(model, fund=Brokerage(D("0.0002"), D("5"), False))
    stock = alternate.quote(STOCK, DAY, "sell", D("50"), 1000)
    fund = alternate.quote(FUND, DAY, "sell", D("5"), 10000)
    assert stock.commission == D("7.50") and stock.exchange_fee == 0
    assert fund.commission == 10 and fund.handling_fee == 2
    assert fund.stamp_duty == fund.transfer_fee == fund.supervision_fee == 0
    assert json.loads(json.dumps(alternate.contract()))["domestic_equity_etf"]["bundled"] is False


def test_historical_boundaries_and_separate_regulatory_fees():
    assert rates(STOCK, date(2022, 4, 28), "buy").transfer == D("0.00002")
    assert rates(STOCK, date(2022, 4, 29), "buy").transfer == D("0.00001")
    for day, stamp, handling in (
        (date(2023, 8, 25), "0.001", "0.0000487"),
        (date(2023, 8, 28), "0.0005", "0.0000341"),
    ):
        for stock in (STOCK, replace(STOCK, symbol="000001.SZ")):
            assert rates(stock, day, "sell").stamp_duty == D(stamp)
            assert rates(stock, day, "buy").stamp_duty == 0
            assert rates(stock, day, "buy").handling == D(handling)
    for exchange, old in ((FUND, "0.000045"), (SHENZHEN, "0.0000487")):
        assert rates(exchange, date(2021, 7, 16), "buy").handling == D(old)
        assert rates(exchange, date(2021, 7, 19), "sell").handling == D("0.00004")
    model = research_costs(stress=True)
    q = model.quote(STOCK, DAY, "sell", D("10"), 1000)
    assert (q.commission, q.handling_fee, q.supervision_fee, q.impact) == (
        D(5), D("0.34"), D("0.20"), D(50),
    )
    assert q.cash_change == D("9939.36")


def test_no_guessing_missing_or_invalid_terms():
    for price in (1.0, D("NaN"), D("-1"), D("0.001"), D("Inf")):
        with pytest.raises(ValueError):
            CashCosts().quote(STOCK, DAY, "buy", price, 100)
    for day in (None, date(2019, 6, 1), date(2027, 1, 1)):
        with pytest.raises(ValueError):
            rates(FUND, day, "buy")
    for rate in ("0.0001", D("-1"), D("NaN"), D("0.3")):
        with pytest.raises(ValueError):
            Brokerage(rate=rate)
    with pytest.raises(ValueError):
        CashCosts(impact_bps=0.015)
    with pytest.raises(ValueError):
        CashCosts().quote(FUND, DAY, "sell", D("1"), 0)
