from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from app.backtest.stock_scenario import ExDateEvent
from scripts.research import mixed_cash_account as account
from tests.test_mixed_account_market import A, F, S, v

DAYS = [A+timedelta(days=i) for i in range(24)]
PICKS = [account.orders.rank.Pick(s, label, D(1), origin) for s, label, origin in (
    (S, "bank", "low"), (F, "半导体", "fund"),
)]


def environment(*, convert=False, terminate=False, ex=21):
    def bar(s, d, close):
        return Row(
            symbol=s, trade_date=d, security_type="stock" if s == S else "fund",
            quality_status="trusted", is_suspect=False, is_suspended=False, adjust_type="none",
            close=D(close), open=D(close), low=D(close)*D(".9"), high=D(close)*D("1.1"),
        )

    prices = {(S, d): bar(S, d, 10) for d in DAYS}
    data = Row(
        quotes=prices, suspended_days=frozenset(), marks={},
        industries={d: {S: "bank"} for d in DAYS},
        events={DAYS[4]: {S: ExDateEvent(D(".1"), D(), "cash_dividend")}},
    )
    etf = Row(
        symbol=F, kind="split" if convert else "cash_dividend", announced_date=A,
        record_date=DAYS[ex-1], ex_date=DAYS[ex], payment_date=None if convert else DAYS[23],
        split_ratio=D(2 if convert else 1), cash_per_share=D() if convert else D(".01"),
        rounding="exact", source_sha256="issuer", plan_sha256="issuer_plan",
    )
    fund = Row(
        listings={F: A}, days=DAYS, suspended=frozenset(), events={(F, DAYS[ex]): etf},
        bars={(F, d): bar(F, d, 1 if not convert or i < ex else ".50")
              for i, d in enumerate(DAYS)},
    )
    catalog = Row(
        can_add=lambda s, d, status: status == "normal",
        admits=lambda s, d: not terminate or d < DAYS[6],
    )
    policy = Row(
        status={k: "normal" for k in prices}, bands={k: ("test", D(11), D(9)) for k in prices},
    )
    limits = {k: (D("1.1"), D(".9")) for k in fund.bars if k not in fund.events}
    return v.Batch(catalog, data, policy, None, fund, limits, DAYS, {}, frozenset())


def launch(*, stress=False, supplemental=False, basket=PICKS, delay=0, **kwargs):
    batch = environment(**kwargs)
    batch.inputs.quotes[S, DAYS[21]].open = D(9)
    book = account.Book(
        account.Setup("blend", 20, delay, supplemental, stress), batch.funds, trace=True,
    )
    for i, d in enumerate(DAYS):
        book.step(batch.day(d), {"blend": basket if i == delay else []})
    return book, book.outcome(DAYS)


@pytest.mark.parametrize("supplemental", [False, True])
@pytest.mark.parametrize("stress", [False, True])
def test_common_cash_two_products_and_separate_distributions(stress, supplemental):
    book, r = launch(stress=stress, supplemental=supplemental, ex=19)
    assert r["trades"] == 4 and not book.holdings
    assert r["stock_gross"] == 50 and r["tax"] == 10
    assert r["audit"]["reject_limit_down"] == 1
    assert [f[1] for f in book.fills if f[2] == S] == [DAYS[1], DAYS[22]]
    assert r["audit"]["mixed_days"] == 20
    assert r["fees"]["stamp_duty"] == D("2.50")
    assert r["fees"]["commission"] == 20
    assert r["fund_paid"] == book.fills[1][3]*D(".01")
    rows = r["trace"]["daily"]
    assert rows[0][1:3] == (50000, 50000)
    assert rows[21][4] == 0 and rows[21][5] == r["fund_paid"]
    assert rows[-1][2] == rows[-2][2]+r["fund_paid"]
    assert r["final"] == 50000+r["stock_gross"]-r["tax"]+r["fund_paid"]-r["friction"]
    assert r["stock_pnl"]+r["fund_pnl"] == r["final"]-50000


def test_fund_conversion_cancels_sale_and_does_not_reissue_stale_target():
    book, r = launch(convert=True)
    assert r["splits"] == 1 and r["trades"] == 3
    assert r["audit"]["reject_action_or_halt"] == 1
    assert r["audit"]["second_orders"] == 1
    assert book.holdings == {F: 2*book.fills[1][3]} and not book.required()
    assert book.detail[20][4] == book.detail[21][4]


def test_unknown_succession_preserves_opening_inventory_and_no_outcome():
    book, r = launch(terminate=True)
    assert r["blocked"].startswith("pending succession")
    assert r["completed_closes"] == 6 and S in book.holdings and F in book.holdings
    assert "total" not in r and "final" not in r


def test_offset_is_an_actual_wait_and_a_cash_account_is_a_valid_path():
    book, r = launch(delay=3, basket=[])
    assert r["total"] == r["drawdown"] == r["trades"] == 0
    assert r["flat_days"] == 24 and r["sharpe"] is None
    assert r["first_signal"] == DAYS[3]
    assert not book.required() and book.cash == 50000
    with pytest.raises(ValueError, match="calendar"):
        book.outcome(DAYS[:-1])
