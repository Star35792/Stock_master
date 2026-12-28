import json
from datetime import date, timedelta
from decimal import Decimal as D, localcontext
from types import SimpleNamespace as Row

import pytest

from app.backtest.stock_scenario import ExDateEvent
from scripts.research import attribute_mixed_trace as a
from tests import test_mixed_cash_account as book

S, F, T = book.S, book.F, "515880.SH"
DAYS = [
    a.BASE-timedelta(days=2), a.BASE-timedelta(days=1), a.BASE,
    *(date(2026, 1, 5)+timedelta(days=i) for i in range(18)),
    a.END-timedelta(days=1), a.END, a.END+timedelta(days=1),
]


def market_contract(m):
    m.sha256, m.evidence_sha256 = a.MARKET_SHA256, a.venue.RECEIPTS
    m.research_only, m.pit_verified = True, False
    m.listings = dict.fromkeys(a.INDUSTRIES, m.days[0])
    return m


def decoded(value):
    return json.loads(json.dumps(value, default=str))


def cross_year():
    # A deliberately short synthetic session calendar with both real period anchors.
    def event(s, kind, record, ex, *, ratio="1", cash="0", payment=None):
        return Row(
            symbol=s, kind=kind, record_date=DAYS[record], ex_date=DAYS[ex],
            announced_date=DAYS[0], payment_date=None if payment is None else DAYS[payment],
            cash_per_share=D(cash), split_ratio=D(ratio), source_sha256="src", plan_sha256="plan",
            rounding="ceiling" if kind == "merge" else "exact",
        )

    def bar(s, i):
        p = D(10)
        if s == F and i >= 5:
            p = D(5 if i < 21 else "4.975")
        elif s == T and i >= 7:
            p = D(28)
        return Row(
            symbol=s, trade_date=DAYS[i], security_type="stock" if s == S else "fund",
            quality_status="trusted", is_suspect=False, is_suspended=False, adjust_type="none",
            close=p, open=p, low=p*D(".9"), high=p*D("1.1"),
        )

    events = [
        event(T, "cash_dividend", 1, 2, cash=".015", payment=4),
        event(F, "split", 3, 5, ratio="2"),
        event(T, "merge", 6, 7, ratio=".35806260"),
        event(F, "cash_dividend", 20, 21, cash=".025", payment=23),
    ]
    m = market_contract(Row(
        days=DAYS, suspended={(F, DAYS[4])}, events={(e.symbol, e.ex_date): e for e in events},
        bars={(s, d): bar(s, i) for s in (F, T) for i, d in enumerate(DAYS) if (s, i) != (F, 4)},
    ))
    stocks = Row(
        quotes={(S, d): bar(S, i) for i, d in enumerate(DAYS)}, marks={}, suspended_days=set(),
        industries={d: {S: "bank"} for d in DAYS},
        events={DAYS[3]: {S: ExDateEvent(D(".1"), D(), "cash_dividend")}},
    )
    catalog = Row(can_add=lambda *_: True, admits=lambda *_: True)
    policy = Row(
        status=dict.fromkeys(stocks.quotes, "normal"),
        bands=dict.fromkeys(stocks.quotes, ("test", D(11), D(9))),
    )
    limits = {k: a.venue.asset(k[0]).price_limits(b.close, D(".1"))
              for k, b in m.bars.items() if k not in m.events}
    batch = a.venue.Batch(catalog, stocks, policy, None, m, limits, DAYS, {}, frozenset())
    setup = a.account.Setup("blend", 20, 0, False, False)
    b = a.account.Book(setup, m, trace=True)
    basket = [*book.PICKS, a.account.orders.rank.Pick(T, a.INDUSTRIES[T], D(1), "fund")]
    for i, day in enumerate(DAYS):
        b.step(batch.day(day), {"blend": basket if i == 0 else []})
    return decoded(b.outcome(DAYS)), m


def test_both_anchors_cash_entitlements_suspension_conversion_and_costs():
    row, market = cross_year()
    assert row["splits"] == row["merges"] == 1
    assert row["tax"] == "5.00"
    before = decoded(row)
    with localcontext(prec=7):
        result = a.attribute(row, market)
    assert row == before
    full, h = result["full"], result["h1"]
    assert full["sessions"] == 24 and h["sessions"] == 20
    assert full["fund_pnl"] == D(row["fund_pnl"]) == D("9.94")
    assert full["stock_pnl"] == D(row["stock_pnl"])
    assert full["fund_paid"] == D("32.50")
    assert h["fund_paid"] == D("7.50")
    assert h["fund_pnl"] == D("27.44") and h["total_pnl"] == D("57.39")
    assert h["stock_pnl"] == D("29.95") and h["stock_cost"] == D("15.05")
    assert set(h["funds"]) == a.INDUSTRIES.keys()
    chip, tel = h["funds"][F], h["funds"][T]
    assert (chip["start_units"], chip["end_units"]) == (500, 1000)
    assert (chip["start_value"], chip["end_value"]) == (5000, 4975)
    assert chip["end_due"] == 25 and not chip["pnl"] and not chip["trade_days"]
    assert chip["held_days"] == 20 and chip["spans"] == [[str(DAYS[3]), str(a.END)]]
    assert tel["held_days"] == 18 and tel["last_held"] == str(DAYS[20])
    assert tel["start_due"] == tel["cash_paid"] == D("7.50")
    assert tel["end_due"] == tel["end_units"] == tel["buy_amount"] == 0
    assert tel["trade_days"] == tel["sells"] == 1 and tel["sell_amount"] == 180*28
    assert tel["cost"] == h["fund_cost"] == D("12.56")
    assert tel["pnl"] == h["fund_pnl"]
    rows = row["trace"]["daily"]
    assert tel["avg_weight"] == sum(
        D(5000 if i < 7 else 5040)/D(rows[i][1]) for i in range(3, 21)
    )/20
    assert all(
        not (v["spans"] or v["pnl"] or v["avg_weight"]) for s, v in h["funds"].items()
        if s not in (F, T)
    )


@pytest.mark.parametrize("stress", [False, True])
@pytest.mark.parametrize("basket", [book.PICKS, []])
def test_flat_or_sold_before_distribution_and_missing_period_boundary(stress, basket):
    _, row = book.launch(basket=basket, stress=stress, ex=19)
    m = market_contract(book.environment(ex=19).funds)
    result = a.attribute(row, m)
    assert result == a.attribute(decoded(row), m)
    assert result["h1"] is None
    fund = result["full"]["funds"][F]
    assert fund["cash_paid"] == row["fund_paid"]
    assert fund["pnl"] == row["fund_paid"]-fund["cost"] == row["fund_pnl"]
    assert fund["end_units"] == 0 and fund["buy_amount"] == fund["sell_amount"]
    assert fund["held_days"] == (20 if basket else 0)
    assert fund["last_held"] == (str(book.DAYS[20]) if basket else None)


@pytest.mark.parametrize("change", [
    "halt", "event", "open", "close", "due", "balance", "fee", "order", "missing",
    "terminal", "cash", "cost", "digest", "skipped", "market", "receipt", "exposure",
])
def test_mismatch_never_returns_partial_totals(change):
    row, m = cross_year()
    t = row["trace"]
    if change == "halt":
        m.suspended = set()
    elif change == "event":
        m.events[T, DAYS[7]].split_ratio = D(".5")
    elif change == "open":
        m.bars[F, DAYS[1]].open += D(".001")
    elif change == "close":
        m.bars[T, DAYS[9]].close -= D(".001")
    elif change in ("due", "balance"):
        t["daily"][2][5 if change == "due" else 4] = "0"
        t["daily"][2][3] = "5007.50" if change == "due" else "15000"
    elif change == "fee":
        row["fees"]["commission"] = "0"
    elif change in ("order", "cost", "cash"):
        f = t["fills"][0]
        f[{"order": 0, "cost": 6, "cash": 8}[change]] = "2026-07-01" if change == "order" else "5"
        row["fills_sha256"] = a.account.replay.digest(t["fills"])
    elif change == "missing":
        row.pop("trace")
    elif change == "terminal":
        t["holdings"][F][0] += 1
    elif change == "digest":
        t["fills"][0][3] += 100
    elif change == "skipped":
        t["daily"][5][0] = t["daily"][6][0]
    elif change == "market":
        m.sha256 = "changed"
    elif change == "receipt":
        m.evidence_sha256 = "changed"
    else:
        row["fund_exposure"] = 0.0
    with pytest.raises(ValueError):
        a.attribute(row, m)
