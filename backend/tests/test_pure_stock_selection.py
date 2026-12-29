"""Synthetic controls for the pure-stock panel, ranks and close-time proofs."""

from collections import Counter
from dataclasses import replace
from datetime import date
from decimal import Decimal as D, localcontext
from fractions import Fraction
from random import Random
from statistics import median
from types import SimpleNamespace

import pytest

from scripts.research import pure_stock_selection as q, pure_stock_signals as signals
from tests import test_main_board_price_panel as history, test_main_board_price_queues as fixture

panel = q.stock.panel
code = history.code


def _sample(cash, *, stable=None):
    stocks, inputs = [], {}
    for i, years in enumerate(cash, 1):
        years = tuple(map(D, years)) if years else None
        total = sum(years) if years else None
        ratio = Fraction(total) / 30 if total else None
        stocks.append(fixture._stock(i, payout=ratio)._replace(cash_3y=total))
        inputs[code(i)] = panel.SelectionInputs(D(10), years, stable[i-1] if stable else D("-.2"))
    return stocks, inputs


def test_closed_years_are_detached_roll_forward_and_drop_ambiguous_ex_dates():
    with history.fixture.market(4, start=date(2023, 12, 30), sessions=5) as (con, days, universe):
        history._simple(con)
        con.execute("""
            ALTER TABLE panel ADD COLUMN volume_stability_20 DECIMAL(24,10) DEFAULT -.125;
            INSERT INTO market.corporate_action
                (symbol,ex_date,action_type,cash_dividend,source_name,id) VALUES
                ('000001.SZ','2020-06-01','cash_dividend',.10,'test',1),
                ('000001.SZ','2021-06-01','cash_dividend',.20,'test',2),
                ('000001.SZ','2022-06-01','cash_dividend',.30,'test',3),
                ('000001.SZ','2023-06-01','cash_dividend',.33,'test',4),
                ('000001.SZ','2023-12-31','cash_dividend',.07,'test',5),
                ('000001.SZ','2024-01-02','cash_dividend',9,'test',6),
                ('000001.SZ','2024-01-03','mixed',.02,'test',7)
        """)
        old, proof, tape = history._sample(con, days, universe)
        seen = {}

        def observe(d, stocks, inputs, trends):
            assert tuple(old[d].values()) == stocks
            assert trends[code(1)] == (D("-.1"), D(".15"))
            seen[d] = inputs

        assert proof == panel._panel(
            con, days, universe, tape, days[0], observe, selection_inputs=True,
        )
        assert [seen[d][code(1)].annual_cash for d in days] == [
            (D(".1"), D(".2"), D(".3")), (D(".1"), D(".2"), D(".3")),
            (D(".2"), D(".3"), D(".4")), (D(".2"), D(".3"), D(".4")), None,
        ]
        assert seen[days[0]][code(2)] == (D(5), None, D("-.125"))
        with pytest.raises(TypeError):
            seen[days[0]][code(1)] = None


def test_income_floor_and_cut_are_exact_and_preserve_missing_order():
    stocks, inputs = _sample([
        (1, 1, 7), (2, 2, 2), (4, 4, ".5"), None, (2, 2, "2.00000000001"),
    ])
    with localcontext(prec=4):
        result = q.day(stocks, inputs, verify=True)
    assert fixture._names(result, "income") == [1, 3, 5, 2, 4]
    assert fixture._names(result, "floor") == [2, 5, 1, 3, 4]
    assert fixture._names(result, "cut") == [1, 5, 2, 3, 4]
    assert result["income"] == q.stock.day(stocks)[0]["income"]
    assert result.dividends == 4


def test_volume_ranks_include_missing_and_retain_the_same_pool():
    stocks, inputs = _sample(
        [None] * 6, stable=[None, D("-.1"), D("-.1"), D("-.4"), D(), D()],
    )
    stocks[1] = stocks[1]._replace(liquidity=D(100))
    stocks[2] = stocks[2]._replace(volatility=D(".001"))
    stocks[5] = stocks[5]._replace(liquid=False)
    result = q.day(stocks, inputs, verify=True)
    # Twice the low-volatility rank + amount rank + stability rank; income is tied.
    # 1: 10+3+8, 2: 10+8+3, 3: 0+3+3, 4: 10+3+6, 5: 10+3+0.
    assert fixture._names(result, "volume") == [3, 5, 4, 1, 2]
    assert result.eligible == 5 and result.stability == 4


def test_positive_gate_after_top_sixteen_and_fragile_uses_unrounded_values():
    stocks, inputs = _sample([None] * 20)
    for i, now in enumerate(("0", ".02", ".0199999999", ".0200000001", "0.0000000001")):
        stocks[i] = fixture._stock(i+1, now=now)
    result = q.day(stocks, inputs, verify=True)
    for arm in ("income", "floor", "cut", "volume"):
        assert fixture._names(result, arm) == list(range(2, 17))
    assert result["value"] == ()
    assert fixture._names(result, "fragile") == [2, 3, 5]
    assert result["fragile"][-1].z == 0
    assert result["fragile"][0] is result["income"][0]


@pytest.mark.parametrize("n", [5, 6, 7, 8, 9, 40])
def test_leave_one_out_value_ranks_have_no_trend_gate_and_keep_the_fixed_limit(n):
    stocks, inputs = _sample([(i, i, i) for i in range(1, n+1)])
    stocks[-1] = stocks[-1]._replace(momentum_60=D("-.1"), z=D("-1"))
    result = q.day(stocks, inputs, previous=inputs)
    expected = {}
    for i in range(1, n+1):
        me = result.watch[code(i)]
        others = [Fraction(j, 10) for j in range(1, n+1) if j != i]
        assert me.conservative == Fraction(i, 10)
        assert me.peer_yield == (median(others) if n >= 6 else None)
        assert (me.peers_up, me.peers) == (n - 1 - int(i != n), n - 1)
        assert (me.liq_rank, me.vol_rank, me.yield_rank) == (n-1, n-1, 2*(n-i))
        if me.peer_yield is not None and me.conservative > me.peer_yield:
            expected[i] = me.conservative - me.peer_yield
    assert fixture._names(result, "value") == sorted(expected, key=expected.get, reverse=True)[:16]
    assert code(n) not in [p.symbol for p in result["income"]]
    fresh = q.day(stocks, inputs)
    assert (code(n) in fresh.trends) is (n >= 6)
    if n >= 6:
        assert fresh["value"][0].z == D("-1")
        assert fresh.watch[code(n)].yield_score == Fraction(n, 10)
        assert q.evidence([1], {1: fresh})["watch_days"] == len(fresh.trends)


def test_special_payout_dividend_cut_and_unknown_industry_are_not_buy_signals():
    stocks, inputs = _sample(
        [(1, 1, 1)] * 5 + [(1, 1, 12), (6, 7, 3), (7, 2, 2), (9, 9, 9), None],
    )
    stocks[8] = stocks[8]._replace(industry="unknown")
    result = q.day(stocks, inputs)
    # The high special payout is capped at the median. The large cut fails the
    # continuity check even though the conservative yield exceeds its peers.
    assert fixture._names(result, "value") == [8]
    assert result.watch[code(6)].conservative == Fraction(1, 10)
    assert result.watch[code(7)].conservative == Fraction(3, 10)
    assert result.watch[code(9)].peer_yield is result.watch[code(9)].peers is None
    missing = result.watch[code(10)]
    assert missing.yield_score is missing.annual_cash is missing.yield_rank is None
    assert missing.peer_yield is missing.conservative is None
    # Missing yields and unknown industries cannot fill the five-peer minimum.
    for i in (1, 2, 3):
        stocks[i] = stocks[i]._replace(industry="unknown")
    assert q.day(stocks, inputs)["value"] == ()


def test_value_matches_independent_cross_section_with_irregular_prices_and_ties():
    rng = Random(817)
    cash = [tuple(rng.randrange(1, 6) for _ in range(3)) if i % 7 else None for i in range(72)]
    stocks, inputs = _sample(cash)
    yields = {}
    for i, v in enumerate(stocks):
        price = D(rng.randrange(5, 12))
        inputs[v.symbol] = inputs[v.symbol]._replace(close=price)
        stocks[i] = v._replace(
            industry=("a", "b", "c")[i % 3], liquidity=D(rng.randrange(1, 7)),
            volatility=D(rng.randrange(1, 5)), liquid=i % 11 != 0,
            yield_score=Fraction(v.cash_3y)/(3*Fraction(price)) if v.cash_3y else None,
        )
        if stocks[i].liquid and cash[i]:
            yields[i] = Fraction(min(median(cash[i]), cash[i][2]), int(price))
    pool = [i for i, v in enumerate(stocks) if v.liquid]
    spreads = {}
    for i, own in yields.items():
        peers = [
            y for j, y in yields.items() if i != j and stocks[i].industry == stocks[j].industry
        ]
        if len(peers) >= 5:
            spreads[i] = own - median(peers)

    def rank(xs, x):
        return sum(int(v < x) + int(v <= x) for v in xs) - 1

    expected = []
    for i, spread in spreads.items():
        if spread <= 0 or cash[i][2] < min(cash[i][:2]):
            continue
        risk = rank([stocks[j].volatility for j in pool], stocks[i].volatility)
        amount = rank([-stocks[j].liquidity for j in pool], -stocks[i].liquidity)
        premium = rank([-v for v in spreads.values()], -spread)
        expected.append((risk+amount+premium, stocks[i].symbol))
    assert len(expected) > 16
    result = q.day(stocks, inputs)
    assert [p.symbol for p in result["value"]] == [s for _, s in sorted(expected)[:16]]


def test_only_current_or_previously_selected_names_are_tracked_outside_the_buy_pool():
    stocks, inputs = _sample([None] * 17)
    first = q.day(stocks, inputs)
    assert code(17) not in first.trends
    # The first name drops below the liquidity requirement, one quote disappears,
    # and a third has zero momentum. A later entrant cannot leak into the first day.
    stocks[0] = stocks[0]._replace(liquid=False)
    stocks[1] = stocks[1]._replace(momentum_60=None, z=None)
    stocks[2] = stocks[2]._replace(momentum_60=D(), z=D())
    observations = {v.symbol: (v.momentum_20, v.momentum_60) for v in stocks}
    observations[code(1)] = (D("-0.04"), D("-0.06"))
    observations.pop(code(2))
    second = q.day(stocks, inputs, previous=first.trends, observations=observations)
    assert code(17) in second.trends and code(17) not in first.trends
    assert second.trends[code(1)] == (D("-0.04"), D("-0.06"))
    assert second.trends[code(2)] == (None, None)
    assert second.trends[code(3)] == (D(".05"), D())
    assert second.watch[code(1)] is second.watch[code(2)] is None
    assert second.watch[code(3)].liquidity == D(12000)
    assert second.watch[code(17)].volatility == D(".01")
    with pytest.raises(TypeError):
        first.watch[code(1)] = None
    assert all(p.symbol not in {code(1), code(2), code(3)} for p in second["income"])
    assert tuple(second.values()) == tuple(second.queues.values())
    with pytest.raises(TypeError):
        second.trends[code(1)] = (None, None)
    proof = q.evidence([1, 2], {1: first, 2: second})
    assert proof["trend_days"] == 33 and proof["observed_60"] == proof["observed_20"] == 32
    bad = replace(first, trends={**first.trends, code(17): (None, None)})
    with pytest.raises(ValueError, match="noncausal"):
        q.evidence([1, 2], {1: bad, 2: second})
    changed = replace(second, trends={**second.trends, code(2): (None, D())})
    assert proof["trends_sha256"] != q.evidence([1, 2], {1: first, 2: changed})["trends_sha256"]
    changed = replace(second, watch={**second.watch, code(3): None})
    assert proof["watch_sha256"] != q.evidence([1, 2], {1: first, 2: changed})["watch_sha256"]


def test_trend_panel_still_observes_a_stock_after_buy_eligibility_is_lost():
    with history.fixture.market(4) as (con, days, universe):
        history._simple(con)
        con.execute("""
            ALTER TABLE panel ADD COLUMN volume_stability_20 DECIMAL(24,10) DEFAULT -.5;
            UPDATE control.market.security_status_event SET status='st'
              WHERE trade_date='2024-01-04' AND symbol='000001.SZ';
            UPDATE panel SET momentum_60=-.05
              WHERE trade_date='2024-01-04' AND symbol='000001.SZ';
        """)
        old, proof, tape = history._sample(con, days, universe)
        assert code(1) not in old[days[1]]
        seen = {}

        def observe(d, stocks, inputs, trends):
            assert set(inputs) == set(old[d])
            seen[d] = trends[code(1)]

        assert panel._panel(
            con, days, universe, tape, days[0], observe, selection_inputs=True,
        ) == proof
        assert seen[days[0]] == (D("-.1"), D(".15"))
        assert seen[days[1]] == (D("-.1"), D("-.05"))


@pytest.mark.parametrize("change", [
    {"close": D(12)}, {"annual_cash": None}, {"annual_cash": (D(1), D(1), D(1))},
    {"annual_cash": (D(), D(2), D(2))}, {"volume_stability_20": D(".1")},
    {"volume_stability_20": D("NaN")},
])
def test_malformed_or_misaligned_inputs_fail_closed(change):
    stocks, inputs = _sample([(2, 1, 1)])
    inputs[code(1)] = inputs[code(1)]._replace(**change)
    with pytest.raises(ValueError):
        q.day(stocks, inputs)


@pytest.mark.parametrize("n", [4, 5, 6, 7])
@pytest.mark.parametrize("reason", ["illiquid", "missing_trend", "lost_eligibility"])
def test_outside_pool_cash_watch_uses_only_five_or_more_actual_peers(n, reason):
    stocks, inputs = _sample([(i, i, i) for i in range(1, n+1)]+[(8, 9, 1), (1000, 1000, 1)])
    s, untracked = code(n+1), code(n+2)
    stocks[-1] = stocks[-1]._replace(liquid=False)
    extra = {}
    if reason == "illiquid":
        stocks[-2] = stocks[-2]._replace(liquid=False)
    elif reason == "missing_trend":
        stocks[-2] = stocks[-2]._replace(momentum_60=None, z=None)
    else:
        stocks.pop(-2)
        stocks[-1] = stocks[-1]._replace(old_rank=n+1)
        cash = inputs.pop(s)
        extra = dict(holding_inputs={s: panel.HoldingInputs(cash.close, cash.annual_cash, "alpha")})
    base = q.day(stocks, inputs)
    result = q.day(stocks, inputs, previous=(s,), **extra)
    assert result.queues == base.queues and result.inputs_sha256 == base.inputs_sha256
    assert result.eligible == base.eligible == n
    assert untracked not in result.watch
    assert all(p.symbol != s for queue in result.values() for p in queue)
    owner = result.watch[s]
    assert owner.annual_cash == (D(8), D(9), D(1))
    assert owner.yield_score == Fraction(3, 5)
    assert owner.conservative == Fraction(1, 10)
    assert owner.liq_rank is owner.vol_rank is owner.yield_rank is None
    assert owner.liquidity is owner.volatility is None
    assert owner.peer_yield == (median(Fraction(i, 10) for i in range(1, n+1)) if n >= 5 else None)
    assert (result.watch[code(1)].peer_yield is None) == (n < 6)
    for rule in ("cut", "cut_or_replace", "cut_or_reinvest"):
        assert signals._reason(result, s, rule, Counter()) == (
            "cut", dict(annual_cash=owner.annual_cash),
        )


@pytest.mark.parametrize("price,cash", [
    (None, (D(3), D(2), D(1))), (D(10), None), (D(10), (D(3), D(2))),
    (D(0), (D(3), D(2), D(1))), (D(10), (D(3), D(2), D(0))),
])
def test_no_cash_exit_when_quote_or_three_completed_cash_years_missing(price, cash):
    stocks, inputs = _sample([(1, 1, 1)] * 6)
    s = code(7)
    for mapping in ({}, {s: panel.HoldingInputs(price, cash, "alpha")}):
        result = q.day(stocks, inputs, previous=(s,), holding_inputs=mapping)
        assert result.watch[s] is None
        assert signals._reason(result, s, "cut_or_replace", Counter()) is None
    with pytest.raises(ValueError, match="prior watch"):
        q.day(stocks, inputs, holding_inputs={s: panel.HoldingInputs(price, cash, "alpha")})


def test_status_loss_does_not_erase_a_cut_and_never_restores_buy_eligibility():
    with history.fixture.market(8, start=date(2023, 11, 1), sessions=64) as (con, days, universe):
        history._simple(con)
        history.fixture.dividends(con, 8)
        con.execute("""
            ALTER TABLE panel ADD COLUMN volume_stability_20 DECIMAL(24,10) DEFAULT -.5;
            INSERT INTO market.corporate_action
                (symbol,ex_date,action_type,cash_dividend,source_name,id)
            SELECT lpad(i::VARCHAR,6,'0')||'.SZ', DATE '2020-02-02',
                   'cash_dividend',i*.1,'source',i*10000+2020 FROM range(1,9) a(i);
            UPDATE market.corporate_action SET cash_dividend=.02 WHERE id=12023;
            UPDATE market.daily_bar SET close=4
              WHERE symbol='000001.SZ' AND trade_date>='2024-01-01';
            UPDATE control.market.security_status_event SET status='st'
              WHERE trade_date>='2024-01-01' AND symbol='000001.SZ';
            UPDATE control.market.security_industry_history SET effective_to='2024-01-02'
              WHERE symbol='000001.SZ';
            INSERT INTO market.corporate_action
                (symbol,ex_date,action_type,cash_dividend,source_name,id)
            VALUES ('000001.SZ','2024-01-03','mixed',.33,'issuer',99)
        """)
        days = days[-4:]
        old, proof, tape = history._sample(con, days, universe)
        tracked, closes, seen = set(), {}, {}
        s = code(1)

        def observe(d, stocks, inputs, trends, holdings):
            assert set(inputs) == set(old[d]) and holdings.keys() == tracked
            assert tuple(old[d].values()) == stocks
            seen[d] = holdings
            closes[d] = q.day(
                stocks, inputs, previous=tracked, observations=trends, holding_inputs=holdings,
            )
            assert closes[d].queues == q.day(stocks, inputs).queues
            tracked.update(closes[d].trends)

        assert panel._panel(
            con, days, universe, tape, days[0], observe, selection_inputs=True, tracked=tracked,
        ) == proof
        assert seen[days[0]] == {} and s in closes[days[0]].trends
        assert s not in old[days[1]]
        assert seen[days[1]][s] == (D(4), (D(".1"), D(".1"), D(".02")), "one")
        assert closes[days[1]].watch[s].conservative == Fraction(1, 200)
        assert closes[days[1]].watch[s].peer_yield == Fraction(9, 100)
        assert closes[days[2]].watch[s].industry == q.stock.UNKNOWN
        assert closes[days[2]].watch[s].peer_yield is None
        assert signals._reason(closes[days[2]], s, "cut", Counter())[0] == "cut"
        assert closes[days[3]].watch[s] is None
        with pytest.raises(TypeError):
            seen[days[1]][s] = None
        detail = q.evidence(days, closes)
        assert detail["outside_watch_days"] == detail["outside_cut_days"] == 2
        assert detail["outside_peer_days"] == 1 and detail["missing_watch_days"] == 1


def test_verified_build_and_immutable_shortlists(monkeypatch):
    stocks, inputs = _sample([(1, 1, 7), (2, 2, 2)])
    days = [date(2024, 1, 1), date(2024, 1, 2)]
    source = dict(calendar_sha256=q.digest(days))
    baseline = q.stock.day(stocks)[0]["income"]
    expected = q.digest([(d, q.digest(q.stock._projection(baseline))) for d in days])
    original = dict(
        panel=source, arms=dict(income=dict(after_sha256=expected, after=4)),
        totals=dict(eligible=4, income=4),
    )

    def stream(h, observe, *, selection_inputs, progress, tracked):
        assert selection_inputs and progress is None
        for i, d in enumerate(h.days):
            assert tracked == (set(inputs) if i else set())
            trends = {v.symbol: (v.momentum_20, v.momentum_60) for v in stocks}
            observe(d, stocks, inputs, trends, {})
        return source

    monkeypatch.setattr(panel, "stream", stream)
    monkeypatch.setattr(q.reference, "SOURCE", q.digest(source))
    monkeypatch.setattr(q.reference.prior, "PANEL", q.digest(original))
    monkeypatch.setattr(q.reference.prior, "third_control", lambda: {"rules": {"panel": original}})
    h = SimpleNamespace(days=days)
    closes, proof = q.build(h)
    assert q.evidence(days, closes) == proof
    assert proof["vs_income"]["floor"] == dict(
        changed_days=2, membership_changed_days=0, common_picks=4,
    )
    with pytest.raises(TypeError):
        closes[days[0]].queues["floor"] = ()
    key = days[0]
    changed = dict(closes[key], fragile=tuple(reversed(baseline)))
    with pytest.raises(ValueError, match="subsequence"):
        q.evidence(days, {**closes, key: replace(closes[key], queues=changed)})
    with pytest.raises(ValueError, match="reordered"):
        q.evidence(days[::-1], closes)
    original["arms"]["income"]["after_sha256"] = "0"*64
    monkeypatch.setattr(q.reference.prior, "PANEL", q.digest(original))
    with pytest.raises(ValueError, match="control"):
        q.build(h)
