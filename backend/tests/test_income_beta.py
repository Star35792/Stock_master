"""Synthetic H cross-sections, with exact independent checks for the two trend gates."""

import json
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D, localcontext
from fractions import Fraction
from random import Random
from types import SimpleNamespace as Row

import pytest

from scripts.research import income_beta as rule
from tests.test_pure_stock_selection import _sample, code, history, q

RB, RM = rule.ARMS
DAY = date(2024, 6, 3)


def _section(points):
    stocks, inputs = _sample([(1, 1, 1)] * len(points))
    factors = {}
    for i, (momentum, beta) in enumerate(points):
        v, r = stocks[i], D(momentum)
        stocks[i] = v._replace(momentum_60=r, z=q.stock.panel.original._score(r, v.volatility))
        factors[v.symbol] = Row(
            momentum_60=r,
            liquidity_20=v.liquidity,
            volatility_20=v.volatility,
            beta_60=D(beta) if beta is not None else None,
        )
    return stocks, inputs, factors


def _names(row, arm):
    return [p.symbol for p in row.queues[arm]]


def test_signed_beta_self_exclusion_and_relative_strength_in_a_falling_market():
    up = rule.decide(DAY, *_section([(".10", ".75"), (".14", "-1")]))
    # A self-inclusive market would let .10 through because .10 > .75 * .12.
    assert _names(up, RB) == _names(up, RM) == [code(2)]
    down = rule.decide(DAY, *_section([("-.02", 2), ("-.015", 0)]))
    assert not down.original
    assert _names(down, RB) == [code(1)]
    assert _names(down, RM) == [code(2)]
    assert all(p.z < 0 and p.source == "income" for p in down.head)


def test_strict_decimal_boundary_signed_beta_and_both_missing_value_fallbacks():
    section = _section([(".01", b) for b in (1, ".9999999999", "1.0000000001", -1, None)])
    with localcontext(prec=3):
        r = rule.decide(DAY, *section)
    assert _names(r, RB) == [code(2), code(4), code(5)]
    assert _names(r, RM) == [code(5)]
    assert all(x.peers == 4 for x in r.observations)
    for points in [[(".01", 4)], [("-.01", None), ("-.5", None)]]:
        r = rule.decide(DAY, *_section(points))
        assert r.queues[RB] == r.queues[RM] == r.original


def test_market_uses_every_eligible_return_but_tail_never_refills_a_vacancy():
    stocks, inputs, factors = _section([(".01", ".5")] * 16 + [(".8", None), ("-.92", 0)])
    stocks[-1] = stocks[-1]._replace(liquid=False)
    stocks[0] = stocks[0]._replace(industry="single")
    stocks[1] = stocks[1]._replace(industry="unknown")
    # Tie order in the original rank is by symbol regardless of the order of the stock rows.
    stocks = [v._replace(old_rank=i) for i, v in enumerate(reversed(stocks), 1)]
    row = rule.decide(DAY, stocks, inputs, factors)
    assert row.eligible == 17 and len(row.head) == 16
    assert row.original == q.day(stocks, inputs)["income"] == row.head
    assert row.observations[0].peers == 0 and row.observations[1].peers is None
    assert not row.queues[RB] and not row.queues[RM]


def test_full_head_matches_a_leave_one_out_fraction_oracle():
    rng = Random(7)
    for n in range(1, 35):
        points = [
            (D(rng.randrange(-9, 10)) / 10, D(rng.randrange(-30, 30)) / 10 if i % 7 else None)
            for i in range(n)
        ]
        stocks, inputs, factors = _section(points)
        row = rule.decide(DAY, stocks, inputs, factors)
        assert row.original == q.day(stocks, inputs)["income"]
        for arm in rule.ARMS:
            expected = []
            for i, (r, b) in enumerate(points[:16]):
                threshold = 0
                if n > 1 and b is not None:
                    mean = sum(Fraction(v) for j, (v, _) in enumerate(points) if i != j) / (n - 1)
                    threshold = mean * (Fraction(b) if arm == RB else 1)
                if Fraction(r) > threshold:
                    expected.append(code(i + 1))
            assert _names(row, arm) == expected


@pytest.mark.parametrize("beta", [0.5, D("NaN"), D("1e-11"), D("1e14")])
def test_bad_betas_are_not_missing_values(beta):
    stocks, inputs, factors = _section([(1, 1), (2, 1)])
    factors[code(1)].beta_60 = beta
    with pytest.raises(ValueError, match="decimal|DECIMAL"):
        rule.decide(DAY, stocks, inputs, factors)


@pytest.fixture
def panel(monkeypatch):
    sections = [
        _section([("-.02", 2), ("-.015", 0)]),
        _section([(".01", None), (".03", 1)]),
        _section([(".01", 4)]),
    ]
    days = [DAY + timedelta(days=i) for i in range(len(sections))]
    menus = {
        d: Row(day=d, close=q.day(stocks, inputs))
        for d, (stocks, inputs, _) in zip(days, sections, strict=True)
    }
    source = dict(calendar_sha256=q.digest(days))
    reports = {
        d: q.stock.day(stocks, verify=True)[1]
        for d, (stocks, _, _) in zip(days, sections, strict=True)
    }
    base = dict(
        before=5,
        after=3,
        before_sha256=q.digest(
            [(d, x["bands"]["income"]["before_sha256"]) for d, x in reports.items()]
        ),
        after_sha256=q.digest([(d, x["after_sha256"]["income"]) for d, x in reports.items()]),
    )
    archive = dict(
        panel=source,
        arms=dict(income=base),
        pool_sha256=q.digest([(d, x["pool_sha256"]) for d, x in reports.items()]),
    )

    def stream(h, observe, *, selection_inputs, full_factors, progress):
        assert selection_inputs and full_factors
        for d, (stocks, inputs, factors) in zip(h.days, sections, strict=True):
            observe(d, stocks, inputs, {}, factors)
        return source

    monkeypatch.setattr(q.stock.panel.venue, "SAMPLE", len(days))
    monkeypatch.setattr(q.stock.panel, "stream", stream)
    monkeypatch.setattr(rule.reference, "SOURCE", q.digest(source))
    monkeypatch.setattr(rule.reference.prior, "PANEL", q.digest(archive))
    monkeypatch.setattr(
        rule.reference.prior, "third_control", lambda: {"rules": {"panel": archive}}
    )
    token = rule.lake_market._active.set(131)
    try:
        yield Row(days=days), menus, archive, sections
    finally:
        rule.lake_market._active.reset(token)


def test_proof_binds_h_and_the_ordered_membership_changes(panel):
    h, menus, _, _ = panel
    daily, proof = rule.prepare(h, menus)
    rule.verify(daily, menus, json.loads(json.dumps(proof, sort_keys=True)))
    assert proof["missing_beta"] == proof["no_market"] == 1
    assert proof["head"] == proof["few_peers"] == 5
    assert proof["counts"]["H"] == dict(selected=3, empty_days=1, few_peers=3)
    assert proof["differences"]["RB-RM"] == dict(days=1, added=1, removed=1)
    assert proof["differences"]["RB-H"] == dict(days=1, added=1, removed=0)
    with pytest.raises(TypeError):
        daily[DAY] = None
    with pytest.raises(TypeError):
        daily[DAY].queues[RB] = ()
    with pytest.raises(ValueError):
        rule.verify({**daily, DAY: daily[DAY]._replace(total=0)}, menus, proof)
    swapped = {RB: daily[DAY].queues[RM], RM: daily[DAY].queues[RB]}
    with pytest.raises(ValueError, match="gate"):
        rule.verify({**daily, DAY: daily[DAY]._replace(queues=swapped)}, menus, proof)
    with pytest.raises(ValueError):
        rule.verify(daily, dict(reversed(menus.items())), proof)
    del proof["proof_sha256"]
    proof["differences"]["RB-H"]["added"] = 0
    with pytest.raises(ValueError, match="differences"):
        rule.validate_proof(dict(proof, proof_sha256=q.digest(proof)))


@pytest.mark.parametrize(
    ("key", "value"), [("snapshot", 132), ("pit_verified", 0), ("missing_beta", 5), ("head", 6)]
)
def test_wrong_identity_or_impossible_coverage_is_rejected_even_if_rehashed(panel, key, value):
    h, menus, _, _ = panel
    _, proof = rule.prepare(h, menus)
    del proof["proof_sha256"]
    proof[key] = value
    with pytest.raises(ValueError):
        rule.validate_proof(dict(proof, proof_sha256=q.digest(proof)))


@pytest.mark.parametrize("field", ["pool_sha256", "before_sha256", "after_sha256"])
def test_archive_binding_includes_members_not_admitted_by_the_original_gate(
    panel, field, monkeypatch
):
    h, menus, archive, _ = panel
    target = archive if field == "pool_sha256" else archive["arms"]["income"]
    target[field] = "0" * 64
    monkeypatch.setattr(rule.reference.prior, "PANEL", q.digest(archive))
    with pytest.raises(ValueError, match="archive"):
        rule.prepare(h, menus)


def test_changed_h_menu_or_missing_market_observation_fails_closed(panel):
    h, menus, _, sections = panel
    menu = menus[h.days[1]]
    menu.close = replace(menu.close, queues={"income": tuple(reversed(menu.close["income"]))})
    with pytest.raises(ValueError, match="shortlist"):
        rule.prepare(h, menus)
    stocks, inputs, factors = sections[0]
    factors[code(1)].momentum_60 = D(0)
    with pytest.raises(ValueError, match="disagree"):
        rule.decide(DAY, stocks, inputs, factors)
    del factors[code(1)]
    with pytest.raises(ValueError, match="missing"):
        rule.decide(DAY, stocks, inputs, factors)


def test_no_implicit_source():
    with pytest.raises(ValueError, match="snapshot"):
        rule.prepare(None, None)


def _actual(future):
    with history.fixture.market(8, sessions=62) as (con, days, catalog):
        history._actual(con, future=future)
        _, report, tape = history._sample(con, days, catalog, days[60])
        seen = []

        def observe(d, stocks, inputs, trends, factors):
            row = rule.decide(d, stocks, inputs, factors)
            close = q.day(stocks, inputs)
            assert row.original == close["income"] and row.inputs_sha256 == close.inputs_sha256
            seen.append(row)

        assert report == q.stock.panel._panel(
            con, days, catalog, tape, days[60], observe, selection_inputs=True, full_factors=True
        )
        return seen


def test_in_memory_full_factor_panel_is_causal():
    before, after = _actual(D(180)), _actual(D(210))
    assert len(before) == 2 and before[0] == after[0] and before[1] != after[1]
