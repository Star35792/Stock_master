"""Independent rank arithmetic, trend gates, thin sections and ordered summaries."""

import json
from datetime import date, timedelta
from decimal import Decimal as D, localcontext
from fractions import Fraction
from random import Random
from statistics import median
from types import SimpleNamespace

import pytest

from scripts.research import main_board_price_queues as q
from tests import test_main_board_price_panel as history


def _stock(i, *, now=".25", prior=".10", payout=None, label="alpha", ordinal=None, liquid=True):
    now = None if now is None else D(now)
    return q.panel.Stock(
        symbol=f"{i:06d}.SZ", industry=label, old_rank=ordinal or i,
        liquidity_rank=i, liquid=liquid, liquidity=D("12000"),
        momentum_20=D(".05"), momentum_60=now, lagged_60=None if prior is None else D(prior),
        volatility=D(".01"), max_gain=D(".02"),
        cash_3y=D(1) if payout else None, yield_score=payout,
        z=q.panel.original._score(now, D(".01")),
    )


def _names(queues, arm):
    return [int(v.symbol[:6]) for v in queues[arm]]


def test_manual_two_times_mean_ranks_and_missing_income_last():
    stocks = [
        _stock(i, label=label, payout=p and Fraction(p, 30))._replace(
            volatility=D(vol), liquidity=D(amount), momentum_20=D(m20), max_gain=D(gain),
        )
        for i, (vol, amount, m20, gain, p, label) in enumerate([
            (2, 3, 3, 1, 4, "one"), (1, 3, 1, 2, 1, "one"), (1, 1, 3, 5, 1, "two"),
            (4, 2, 1, 4, None, "unknown"), (3, 5, 5, 2, None, "unknown"),
        ], 1)
    ]
    pool, _ = q._pool(stocks)
    scores, single = q._scores(pool)
    assert single == 1
    # Volatility ranks [4,1,1,8,6] plus reversed amount ranks [3,3,8,6,0].
    assert list(scores["rev"].values()) == [12, 5, 14, 15, 14]
    assert list(scores["tail"].values()) == [7, 7, 17, 20, 9]
    assert list(scores["income"].values()) == [7, 7, 12, 22, 14]
    assert list(scores["relative"].values()) == [15, 4, 13, 18, 10]
    queues, stats = q.day(stocks, verify=True)
    assert stats["counts"] == dict(admitted=5, liquid=5, eligible=5, income=3,
                                   unknown=2, singleton=1)
    assert _names(queues, "rev") == [2, 1, 3, 5, 4]
    assert _names(queues, "tail") == [1, 2, 5, 3, 4]
    assert _names(queues, "relative") == [2, 5, 3, 1, 4]
    assert _names(queues, "income") == [1, 2, 3, 5, 4]
    assert stats["bands"]["income"]["cutoff"] is None


def test_old_ordinal_precedes_the_gate_but_all_other_ties_use_code():
    stocks = [_stock(i, ordinal=21-i) for i in range(20, 0, -1)]
    queues, proof = q.day(stocks, verify=True)
    assert _names(queues, "base") == _names(queues, "lag") == list(range(20, 4, -1))
    assert proof["bands"]["base"]["cutoff"] == 16
    assert proof["counts"]["income"] == 0
    for arm in q.ARMS[2:]:
        assert _names(queues, arm) == list(range(1, 17))
        bound = proof["bands"][q.BAND[arm]]
        assert (bound["band"], bound["tied"], bound["clipped"]) == (16, 20, 4)
    assert proof["bands"]["income"]["cutoff"] == 19+19+38


def test_positive_momentum_uses_raw_values_and_never_refills_after_the_cut():
    rows = [
        _stock(1, now="-0.05"), _stock(2, prior="-.2"), _stock(3, now="0", prior="0"),
        _stock(4, now="1e-10", prior="-.05"), _stock(5, now="-1e-10", prior="1e-10"),
        *[_stock(i, now="0", prior="-.4") for i in range(6, 17)],
        *[_stock(i) for i in range(17, 21)],
    ]
    queues, proof = q.day(rows, verify=True)
    for arm in q.ARMS:
        now = arm in {"base", "rev_now", "income"}
        assert _names(queues, arm) == ([2, 4] if now else [1, 5])
        assert queues[arm][-1].z == 0
        assert all(x.source == arm and x.score is None for x in queues[arm])
        assert proof["kept"][arm] == 2
    assert queues["lag"][0].z < 0


def test_complete_pool_and_all_empty_outcomes():
    stocks = [
        _stock(1, liquid=False), _stock(2, now=None), _stock(3, prior=None),
        _stock(4)._replace(momentum_20=None), _stock(5)._replace(max_gain=None),
        _stock(6)._replace(volatility=D()), _stock(7)._replace(volatility=None),
        _stock(8, now="-1", prior="0"), _stock(9, prior="-.02"),
    ]
    queues, proof = q.day(stocks, verify=True)
    assert proof["counts"] == dict(admitted=9, liquid=8, eligible=2,
                                   income=0, unknown=0, singleton=0)
    for arm in q.ARMS:
        assert _names(queues, arm) == ([9] if arm in q.NOW else [])
    for empty in (stocks[:7], ()):
        queues, proof = q.day(empty, verify=True)
        assert set(queues) == set(q.ARMS) and all(not rows for rows in queues.values())
        assert all(not x["band"] and x["cutoff"] is None for x in proof["bands"].values())


def test_exact_yield_and_residual_even_under_rounded_decimal_context():
    rows = [
        _stock(1, payout=Fraction(999999999999, 3000000000001))._replace(
            momentum_20=D(".1000000002")),
        _stock(2, payout=Fraction(1, 3))._replace(momentum_20=D(".1000000001")),
        _stock(3, label="unknown"),
    ]
    with localcontext(prec=4):
        queues, _ = q.day(rows, verify=True)
    assert _names(queues, "income") == [2, 1, 3]
    assert _names(queues, "relative") == [2, 3, 1]


def _reference(stocks):
    # Direct pair comparisons with no shared ranking helper or symbol-based tie split.
    def rank(xs, value):
        return sum(int(x < value)+int(x <= value) for x in xs)-1

    pool = [v for v in stocks if v.liquid]
    amount = [-v.liquidity for v in pool]
    risk = [v.volatility for v in pool]
    income = [-v.yield_score for v in pool if v.yield_score]
    month = [v.momentum_20 for v in pool]
    jump = [v.max_gain for v in pool]
    relative = []
    for v in pool:
        peers = [s.momentum_20 for s in pool if s.industry == v.industry]
        relative.append(v.momentum_20-median(peers) if v.industry != "unknown" else D())
    basis = [rank(amount, amt)+rank(risk, vol) for amt, vol in zip(amount, risk, strict=True)]
    values = dict(
        base=[x.old_rank for x in pool],
        rev=[b+rank(month, x) for b, x in zip(basis, month, strict=True)],
        tail=[b+rank(jump, x) for b, x in zip(basis, jump, strict=True)],
        relative=[b+rank(relative, x) for b, x in zip(basis, relative, strict=True)],
        income=[b+(rank(income, -v.yield_score) if v.yield_score else 2*len(pool)-2)
                for b, v in zip(basis, pool, strict=True)],
    )
    bands = {}
    for k, xs in values.items():
        table = sorted(zip(xs, pool, strict=True), key=lambda x: (x[0], x[1].symbol))
        bands[k] = [v for _, v in table[:16]]
    return {
        name: [v.symbol for v in bands[group] if getattr(v, momentum) > 0]
        for name, group, momentum in [
            ("base", "base", "momentum_60"), ("lag", "base", "lagged_60"),
            ("rev", "rev", "lagged_60"), ("rev_now", "rev", "momentum_60"),
            ("tail", "tail", "lagged_60"), ("income", "income", "momentum_60"),
            ("relative", "relative", "lagged_60"),
        ]
    }


def test_many_tied_candidates_match_independent_pair_counts():
    rng = Random(300)
    for _ in range(6):
        rows = [
            _stock(i, now=rng.randint(-1, 3), prior=rng.randint(-1, 3),
                   liquid=i % 5 != 0, label=rng.choice(["x", "y", "z", "unknown"]),
                   payout=rng.choice([None, None, Fraction(1, 50), Fraction(1, 30)]))._replace(
                       momentum_20=D(rng.randrange(-2, 3)), max_gain=D(rng.randrange(-1, 3)),
                       liquidity=D(rng.randrange(1, 6)), volatility=D(rng.randrange(1, 4)),
                   )
            for i in range(1, 70)
        ]
        actual, _ = q.day(rows, verify=True)
        names = {name: [v.symbol for v in queue] for name, queue in actual.items()}
        assert names == _reference(rows)


def test_true_panel_projection_agrees_with_independent_inputs():
    with history.fixture.market(30, sessions=63) as (con, days, universe):
        history._actual(con)
        daily, _, _ = history._sample(con, days, universe, days[60])
        rows = tuple(daily[days[60]].values())
        queues, proof = q.day(rows, verify=True)
        assert proof["counts"]["admitted"] == len(rows)
        assert proof["counts"]["eligible"] == 1
        assert _names(queues, "base") == _names(queues, "lag") == [1]


@pytest.mark.parametrize("bad", [
    [_stock(1), _stock(1, ordinal=2)], [_stock(2)], [_stock(1)._replace(industry=" ")],
    [_stock(1)._replace(momentum_20=D("NaN"))], [_stock(1)._replace(max_gain=0)],
    [_stock(1)._replace(yield_score=Fraction(1, 5))], [_stock(1)._replace(z=None)],
])
def test_inconsistent_input_rejected(bad):
    with pytest.raises(ValueError):
        q.day(bad)


def test_second_calculation_rejects_broken_single_factor_rank(monkeypatch):
    rows = [_stock(i) for i in range(1, 12)]
    monkeypatch.setattr(q, "twice_ranks", lambda values: dict.fromkeys(values, 0))
    with pytest.raises(ValueError, match="independent"):
        q.day(rows, verify=True)


def test_verified_stream_summary_and_source_checks(monkeypatch):
    h = SimpleNamespace(days=[date(2020, 1, 1)+timedelta(days=i) for i in range(2210)])
    progress = []
    rows = tuple(_stock(i) for i in range(1, 19))
    expected = h.days[-1440:]

    def stream(h, observe, *, progress):
        for d in expected:
            observe(d, rows if d == expected[0] else ())
        progress("last", len(expected), d)
        return dict(
            version=q.panel.VERSION, sessions=len(expected), calendar_sha256=q.digest(expected),
            coverage=dict(eligible=18, liquid=18),
        )

    def cb(*args):
        progress.append(args)

    monkeypatch.setattr(q.panel, "stream", stream)
    out, proof = q.build(h, progress=cb)
    assert list(out) == expected
    assert proof["sessions"] == len(proof["daily"]) == 1440 and len(proof["verified_days"]) == 25
    assert proof["daily"][0][1:3] == ((18, 18, 18, 0, 0, 0), (16,)*7)
    assert proof["arms"]["base"]["empty"] == 1439
    assert proof["arms"]["rev"]["clipped_days"] == 1
    assert proof["arms"]["income"]["max_tied"] == 18
    for a, b in (("base", "lag"), ("rev", "rev_now")):
        assert proof["arms"][a]["before_sha256"] == proof["arms"][b]["before_sha256"]
    assert len(json.dumps(proof, default=str)) < 400000
    assert progress == [("last", 1440, expected[-1])]
    expected.pop(3)
    with pytest.raises(ValueError, match="unordered"):
        q.build(h, progress=cb)
