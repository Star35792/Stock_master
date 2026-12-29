"""Allocation arithmetic and isolated cash ledgers for the matching-budget design."""

from copy import deepcopy
from dataclasses import replace
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from app.backtest.stock_scenario import UnsettledStockAction
from scripts.research import replay_mixed_budget as b
from tests.test_mixed_cash_account import DAYS, F, S, environment

B, C = "512800.SH", "512880.SH"


def _inputs(*, rates=None, stock=True):
    ids = {name: [] for name in b.second.ranks.STOCKS}
    rows = []
    if stock:
        ids["old"] = [0]
        rows = [(S, "bank", 1, ".2")]
    if rates is None:
        rates = {F: ".02", B: ".01"}
    funds = {
        s: Row(symbol=s, industry=b.FUNDS[s], z=D(i), momentum=D(".1"), volatility=D(v))
        for i, (s, v) in enumerate(rates.items(), 1)
    }
    return rows, ids, funds


def _batch(*, convert=False):
    batch = environment(convert=convert)
    for s in (B, C):
        batch.funds.listings[s] = DAYS[0]
        for d in DAYS:
            batch.funds.bars[s, d] = Row(
                symbol=s, trade_date=d, low=D(".9"), high=D("1.1"), open=D(1), close=D(1),
            )
            batch.limits[s, d] = (D("1.1"), D(".9"))
    return batch


def _books(batch, *, stress=False, offset=0, supplemental=False, factory=None):
    factory = factory or b._Accounts()
    return {
        name: factory(
            b.ledger.Setup(name, 20, offset, supplemental, stress), batch.funds, trace=True,
        )
        for name in b.NAMES
    }


def _play(batch, books, queues, dates=DAYS):
    for d in dates:
        market = batch.day(d)
        for book in books.values():
            book.step(market, queues)
    result = {name: book.outcome(dates) for name, book in books.items()}
    b._differences({"accounts": list(result.values())})
    return result


def _allocate(values, *, order=None):
    full = b.queues(*_inputs(rates=dict.fromkeys(values, ".01")))
    reduced = replace(full["risk_core"], multipliers=values)
    plan = {s: b.orders.Target(100, D(".125")) for s in ([S, *values] if order is None else order)}
    return b.allocate(DAYS[0], plan, full["core"], reduced)


def test_integer_split_has_one_tail_unit_and_preserves_reference_code_order():
    item = _allocate({C: D(".25"), F: D(".5"), B: D(1)}, order=[C, S, B, F])
    assert [p.symbol for p in item.picks] == [C, S, B, F]
    assert item.symbols == (F, B, C)
    units = 10**24
    assert item.risk == (units//2, units, units//4)
    floor, extra = divmod(7*units//4, 3)
    assert extra == item.remainder == 1
    assert item.flat == (floor+1, floor, floor)
    assert item.weight == D(".21875")
    assert item.max_error == 0
    for mode in b.FIXED:
        assert sum(item.factors(mode).values()) == D("1.75")


def test_only_selected_etfs_can_receive_money_and_half_even_is_stable():
    first, last = D(".5")+b.UNIT/2, D(".5")+3*b.UNIT/2
    a = _allocate({F: first, B: last, C: D(1)}, order=[B, F])
    assert [p.symbol for p in a.picks] == [B, F]
    assert a.factors("risk_fixed") == {F: D(".5"), B: D(".5")+2*b.UNIT}
    assert set(a.factors("flat_fixed").values()) == {D(".5")+b.UNIT}
    assert a.max_error == b.UNIT/2
    single = _allocate({F: D(".02"), B: D(".3")}, order=[B])
    assert single.flat == single.risk
    assert single.weight == D(".0375")
    empty = _allocate({F: D(".02")}, order=[])
    assert empty.weight == 0 and not empty.picks
    with pytest.raises(ValueError, match="unknown"):
        single.factors("other")


@pytest.mark.parametrize("value", [D(), D("-1"), D("NaN"), D("1.01"), D("1e-25"), None])
def test_invalid_or_rounded_to_zero_multiplier_rejected(value):
    with pytest.raises(ValueError, match="multiplier|underflowed"):
        _allocate({F: value})


def test_misaligned_sources_or_injected_symbols_stop_the_replay():
    groups = b.queues(*_inputs())
    picks = groups["core"]
    rates = groups["risk_core"]
    with pytest.raises(ValueError, match="composition"):
        b.allocate(DAYS[0], {}, picks, replace(rates, multipliers={}))
    with pytest.raises(ValueError, match="composition"):
        b.allocate(DAYS[0], {}, picks, replace(rates, picks=rates.picks[::-1]))
    with pytest.raises(ValueError, match="composition"):
        _allocate({F: D(1)}, order=[C])


@pytest.mark.parametrize("rates", [{}, {F: ".02"}, {F: ".005", B: ".01"}])
def test_empty_single_and_uniform_allocations_reproduce_the_same_cash_path(rates):
    batch = _batch()
    books = _books(batch, supplemental=True)
    result = _play(batch, books, b.queues(*_inputs(stock=False, rates=rates)))
    risk, flat = [result[k] for k in b.FIXED]
    assert risk["budget"] == flat["budget"]
    assert risk["trace"] == flat["trace"] and not any(risk["vs_flat"].values())
    common = risk["budget"]["common"]
    assert common["no_fund"] == 2*int(not rates)
    assert common["one_fund"] == 2*int(len(rates) == 1)
    assert common["different"] == common["dispersed"] == 0
    b._differences(dict(accounts=list(result.values())))  # An audit can be repeated.
    assert risk["flat_days"] == (1 if rates else len(DAYS))
    flat["final"] += D(".01")
    with pytest.raises(ValueError, match="identical assignments"):
        b._differences(dict(accounts=list(result.values())))


@pytest.mark.parametrize("stress", [False, True])
@pytest.mark.parametrize("convert", [False, True])
def test_own_shares_costs_and_entitlements_versus_unmodified_controls(stress, convert):
    batch = _batch(convert=convert)
    books = _books(batch, stress=stress)
    inputs = _inputs()
    queues = b.queues(*inputs)
    assert tuple(queues) == b.NAMES
    result = _play(batch, books, queues)
    reference = b.second.queues(*inputs)
    for name in b.CONTROLS:
        original = b.second.Book(books[name].setup, batch.funds, trace=True)
        for d in DAYS:
            original.step(batch.day(d), reference)
        assert original.outcome(DAYS) == result[name]
    risk, flat = [result[n] for n in b.FIXED]
    assert risk["budget"]["common"] == flat["budget"]["common"]
    assert risk["budget"]["common"]["different"] == 2
    assert risk["budget"]["common"]["nominal_fund_weight"] == D(".1875")
    assert risk["budget"]["targets_sha256"] != flat["budget"]["targets_sha256"]
    for row, first in ((risk, [500, 5600, 2800]), (flat, [500, 4200, 4200])):
        paid = row["trace"]["fills"]
        assert [f[2] for f in paid[:3]] == [S, B, F]
        assert [f[3] for f in paid[:3]] == first
        assert all(f[0] < f[1] and f[8] >= 0 for f in paid)
        assert row["stock_gross"] == 50 and row["splits"] == int(convert)
        assert row["fund_paid"] == (0 if convert else D(".01")*first[2])
        assert row["final"] == 50000+row["stock_pnl"]+row["fund_pnl"]
    assert risk["vs_flat"]["fund_exposure"] == risk["fund_exposure"]-flat["fund_exposure"]


def test_unaffordable_lot_drops_without_substitution_or_reallocation():
    batch = _batch()
    for day in DAYS:
        bar = batch.funds.bars[F, day]
        bar.open, bar.close, bar.low, bar.high = D(10), D(10), D(9), D(11)
        batch.limits[F, day] = (D(11), D(9))
        bar = batch.funds.bars[C, day]
        bar.open, bar.close, bar.low, bar.high = D(80), D(80), D(72), D(88)
        batch.limits[C, day] = (D(88), D(72))
    books = _books(batch)
    queues = b.queues(*_inputs(rates={F: ".20", B: ".01", C: ".01"}))
    result = _play(batch, books, queues, DAYS[:4])
    risk, flat = [result[k] for k in b.FIXED]
    assert books["risk_fixed"].holdings == {S: 500, B: 5600}
    assert books["flat_fixed"].holdings[F] == 200
    assert risk["budget"]["smaller_plans"] == 1 and flat["budget"]["smaller_plans"] == 0
    assert risk["budget"]["common"]["nominal_fund_weight"] == D(".13125")
    assert all(C not in book.holdings for book in books.values())


def test_reference_identities_not_followers_holdings_determine_order():
    batch = _batch()
    books = _books(batch)
    ref, child = books["core"], books["risk_fixed"]
    child.holdings[F] = 300
    ref.days, child.days = [DAYS[0]], [DAYS[0]]
    ref.current = DAYS[0]
    ref.allocation = _allocate({F: D(".5"), B: D(1)}, order=[B, S, F])
    target = child.decision(batch.day(DAYS[0]), {}, D(50000))
    assert list(target) == [B, S, F]
    ref.current = DAYS[1]
    with pytest.raises(ValueError, match="clocks"):
        child.decision(batch.day(DAYS[0]), {}, D(50000))
    ref.current, ref.allocation = DAYS[0], None
    with pytest.raises(ValueError, match="stale"):
        child.decision(batch.day(DAYS[0]), {}, D(50000))


def test_factory_does_not_mix_simultaneous_windows_and_requires_complete_chains():
    batch = _batch()
    factory = b._Accounts()
    full = _books(batch, factory=factory)
    short = _books(batch, factory=factory)
    assert not factory.unbound
    for group in (short, full):
        assert all(group[n].reference is group["core"] for n in b.FIXED)
    assert short["core"] is not full["core"]
    with pytest.raises(ValueError, match="duplicate"):
        factory(full["risk_fixed"].setup, batch.funds, trace=True)
    factory(full["core"].setup, batch.funds, trace=True)
    with pytest.raises(ValueError, match="earlier window"):
        factory(short["core"].setup, batch.funds, trace=True)
    with pytest.raises(ValueError, match="same window first"):
        full["risk_fixed"].outcome(DAYS)


def _fail(*args):
    raise UnsettledStockAction("unavailable distribution")


def test_intraday_reference_failure_does_not_cancel_earlier_frozen_auction(monkeypatch):
    batch = _batch()
    books = _books(batch)
    original = books["core"].stocks.open

    def unsettled(d, *args):
        return _fail() if d == DAYS[1] else original(d, *args)

    monkeypatch.setattr(books["core"].stocks, "open", unsettled)
    result = _play(batch, books, b.queues(*_inputs()))
    assert result["core"]["completed_closes"] == 1
    for name in b.FIXED:
        row = result[name]
        assert "total" not in row and row["completed_closes"] == 2
        assert row["blocked"] == "blocked core reference: unavailable distribution"
        assert row["reference_blocked"] == result["core"]["blocked"]
        assert books[name].fills[0][1] == DAYS[1]
        assert books[name].days == DAYS[:2]


def test_unsettled_terminal_reference_and_earlier_independent_failure(monkeypatch):
    batch = _batch()
    books = _books(batch)
    monkeypatch.setattr(books["core"].stocks, "summary", _fail)

    def earlier(*args):
        raise UnsettledStockAction("earlier own action")

    monkeypatch.setattr(books["flat_fixed"].stocks, "open", earlier)
    result = _play(batch, books, b.queues(*_inputs()))
    risk, flat = [result[n] for n in b.FIXED]
    assert risk["completed_closes"] == len(DAYS) and not flat["completed_closes"]
    assert risk["blocked"] == "blocked core reference: unavailable distribution"
    assert flat["blocked"] == "earlier own action"
    assert all(v["reference_blocked"] == "unavailable distribution" for v in (risk, flat))
    assert not any(k in r for r in (risk, flat) for k in ("total", "budget", "final", "years"))
    assert "blocked" not in result["risk_core"]


def test_later_auction_prices_do_not_enter_the_signal():
    def snapshot(opening):
        batch = _batch()
        bar = batch.funds.bars[B, DAYS[1]]
        bar.open = opening
        books = _books(batch)
        inputs = b.queues(*_inputs())
        for book in books.values():
            book.step(batch.day(DAYS[0]), inputs)
        initial = books["core"].allocation, [books[n].pending for n in b.FIXED]
        for book in books.values():
            book.step(batch.day(DAYS[1]), inputs)
        return initial, books["risk_fixed"].holdings

    initial, first = snapshot(D(1))
    same, second = snapshot(D("1.1"))
    assert initial == same
    assert B in first and B not in second


def _archive():
    fields = ("data", "issuer", "capital", "fill_version", "book_version", "costs",
              "metrics", "pairs_version", "intervals", "offsets")
    records = [
        dict(name=s.name, interval=s.interval, offset=s.offset, stress=s.stress,
             supplemental=s.supplemental, blocked="halt", completed_closes=5,
             **({"reference_blocked": "halt"} if s.name in b.FIXED else {}))
        for s in b.study.settings(b.NAMES)
    ]
    window = dict(calendar_sha256="original", accounts=records)
    return dict(
        **dict.fromkeys(fields), continuous=window, windows=[deepcopy(window) for _ in range(6)],
    )


@pytest.mark.parametrize("name", b.CONTROLS)
def test_all_1120_rows_in_each_control_are_required(name):
    current, prior = _archive(), _archive()
    b.check(current, prior)
    rows = [r for r in current["windows"][-1]["accounts"] if r["name"] == name]
    rows[-1]["completed_closes"] += 1
    with pytest.raises(ValueError, match=name):
        b.check(current, prior)


def test_run_control_settings_and_explicitly_research_only(monkeypatch):
    h = object()
    witness = _archive()

    def replay(history, *, names, queues, book_class, progress, proof):
        assert history is h
        assert names == b.NAMES and queues is b.queues and isinstance(book_class, b._Accounts)
        assert proof["primary"] == "risk_fixed" and proof["baseline"] == "flat_fixed"
        assert proof["interval"] == 60 and proof["plan"] == "926d585"
        assert proof["daily"] == D(".01") and proof["control"] == b.follow.BODY
        return dict(_archive(), rules=proof, research_only=True)

    monkeypatch.setattr(b.study, "replay", replay)
    monkeypatch.setattr(b.follow, "controls", lambda: witness)
    result = b.run(h)
    assert result["version"] == b.VERSION and result["plan"] == b.PLAN
    assert result["research_only"] and not result["automatic_promotion"]
    monkeypatch.setattr(b.second, "DAILY", D(".02"))
    with pytest.raises(ValueError, match="scale"):
        b.run(h)
