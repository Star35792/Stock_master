"""Quarterly event tests with local synthetic evidence and simulated H positions only."""

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from scripts.research import pure_quarter_signals as q
from tests.test_pure_peer_switch import DAYS, NEW, OLD, SYMBOLS, _sample

PUBLISHED = date(2024, 10, 25)


def _item(now=(-3, -2), prior=(12, 10), **kwargs):
    item = q.Quarter(
        OLD, 2024, 3, "comparable", day=PUBLISHED,
        received=date(2026, 12, 26), verified=date(2026, 12, 28),
        batch_id=32, pdf_sha256="0"*64, evidence_sha256="1"*64,
        parent_holder_net_profit=D(now[0]), adjusted_parent_profit=D(now[1]),
        prior_parent_holder_net_profit=D(prior[0]), prior_adjusted_parent_profit=D(prior[1]),
        prior_sources=("current", "current"), bank=False,
    )
    return replace(item, **kwargs)


def _rows(*items):
    return {(v.symbol, v.year, v.quarter): v for v in items}


@pytest.mark.parametrize("prior,now,cross,trend", [
    ((9, 7), (0, 0), "deterioration", "down"),
    ((0, -1), (1, 1), "recovery", "up"),
    ((-4, -3), (-2, -1), "other", "up"),
    ((200, 90), (199, 89), "other", "down"),
    ((0, 1), (-1, -2), "other", "down"),
    ((-1, -2), (0, 1), "other", "up"),
    ((100, 50), (100, 50), "other", "flat"),
    ((100, 50), (90, 50), "other", "one_equal"),
    ((50, 20), (48, 21), "other", "opposite"),
])
def test_two_directions_are_absolute_amounts_with_exact_zero(prior, now, cross, trend):
    value = q._direction(_item(now, prior))
    assert (value["cross"], value["change"]) == (cross, trend)
    assert value["zero"] == (0 in (*prior, *now))
    assert value["still_positive_down"] == (trend == "down" and min(*prior, *now) > 0)
    assert value["narrower_loss"] == (trend == "up" and max(*prior, *now) < 0)


@pytest.mark.parametrize("kwargs", [
    dict(quarter=2), dict(quarter=True), dict(year=2019), dict(day=None),
    dict(day=date(2024, 9, 30)), dict(received=None), dict(verified=None),
    dict(verified=PUBLISHED), dict(invalidated=date(2024, 9, 9)), dict(batch_id=False),
    dict(prior_sources=("percentage", "current")), dict(pdf_sha256="ab"),
    dict(evidence_sha256=None), dict(parent_holder_net_profit=1.0),
    dict(adjusted_parent_profit=D("NaN")), dict(prior_adjusted_parent_profit=None),
    dict(prior_sources=("previous", "current")), dict(prior_sources=()),
])
def test_unknown_provenance_or_incomplete_money_cannot_be_comparable(kwargs):
    rows = _rows(_item(**kwargs))
    with pytest.raises(ValueError):
        q._check_item(rows, next(iter(rows)))


def test_linked_prior_is_independently_checked_even_if_current_reports_both():
    prior = _item(
        now=(12, 10), year=2023, day=date(2023, 10, 25), batch_id=31, pdf_sha256="2"*64,
    )
    current = _item(
        prior_day=prior.day, prior_batch_id=prior.batch_id, prior_pdf_sha256=prior.pdf_sha256,
    )
    key = OLD, 2024, 3
    q._check_item(_rows(prior, current), key)
    q._check_item(_rows(prior, replace(current, prior_sources=("current", "previous"))), key)
    for bad in (
        replace(prior, batch_id=30), replace(prior, day=date(2023, 10, 26)),
        replace(prior, quarter=1), replace(prior, adjusted_parent_profit=D("10.01")),
        replace(prior, invalidated=date(2024, 7, 31)),
    ):
        with pytest.raises(ValueError, match="same-season|same-quarter"):
            q._check_item(_rows(bad, current), key)
    first = _item(year=2020, day=date(2020, 10, 9))
    q._check_item(_rows(first), (OLD, 2020, 3))


def test_holiday_shared_release_not_rescheduled_for_revisions_or_new_holdings():
    days = [PUBLISHED+timedelta(days=n) for n in (0, 3, 4, 5, 6)]
    weekend = PUBLISHED+timedelta(days=1)
    rows = _rows(
        _item(), _item(symbol=NEW, day=weekend, invalidated=days[1]),
        _item(symbol=SYMBOLS[1], invalidated=weekend),
        _item(symbol=SYMBOLS[2], day=days[-2]),
        _item(symbol=SYMBOLS[3], day=days[-1]),
        _item(symbol=SYMBOLS[4], status="unknown", day=None),
        _item(symbol=SYMBOLS[5], day=PUBLISHED-timedelta(days=1)),
        _item(symbol=SYMBOLS[6], day=weekend, received=weekend, verified=days[1]),
        _item(symbol=SYMBOLS[7], day=weekend, received=weekend, verified=weekend),
    )
    timeline, records = q._schedule(rows, days, days[0])
    mapped = {v["symbol"]: v for v in records}
    assert list(sorted(timeline)) == [days[1], days[-1]]
    assert mapped[OLD]["actual"] == "not_locally_verified"
    assert mapped[NEW]["reconstructed"] == "available"
    assert mapped[SYMBOLS[1]]["reconstructed"] == "invalidated"
    assert "direction" not in mapped[SYMBOLS[1]]
    assert mapped[SYMBOLS[2]]["timing"] == "last_close"
    assert mapped[SYMBOLS[3]]["timing"] == "not_mature"
    assert mapped[SYMBOLS[4]]["timing"] == "undated"
    assert mapped[SYMBOLS[5]]["timing"] == "before_calendar"
    assert mapped[SYMBOLS[6]]["actual"] == "not_locally_verified"
    assert q._clock_summary(records)["actual_actionable"] == 1
    assert q._clock(_item(), days, days[2]) == (days[1], "before_sample")
    assert q._available(_item(prior_day=days[1]), days[1], strict=False) == "not_yet_public"
    assert q._available(_item(prior_invalidated=weekend), days[1], strict=False) == "invalidated"


def test_four_cost_layers_have_to_hold_in_same_household_and_before_the_open():
    shares, none = {OLD: 100}, {}
    a = shares, shares, none, none
    b = none, none, shares, shares
    all_four = (shares,)*4
    raw, current, censored = q._held(OLD, {
        0: (a, a, False), 1: (b, b, False), 2: (all_four, all_four, True),
        3: ((none,)*4, all_four, False), 4: (all_four, (*a[:2], shares, None), False),
    })
    assert current == [] and censored == [2]
    assert [x["mask"] for x in raw] == [3, 12, 15, 0, 7]


def _event(s, year, quarter, sector, side, **overrides):
    direction = q._direction(_item(now=(1, 1) if side == "down" else (20, 20)))
    opts = dict(
        symbol=s, year=year, day=date(year, 10, 12), quarter=quarter,
        industry=sector, direction=direction, identity="nonbank", on_b=True, held=True,
        launch_years=[2021, 2022, 2023, 2024], market={"status": "normal"},
        company_action=False,
    )
    return {**opts, **overrides}


def test_primary_crossings_cannot_borrow_auxiliary_or_duplicate_holdings():
    rows = [
        _event(
            s, 2021+i%3, 3, "A", "down", direction=q._direction(_item()),
        ) for i, s in enumerate(SYMBOLS[:10])
    ]
    mirror = [
        _event(
            s, 2021+i%3, 1, "A", "up", direction=q._direction(_item(now=(5, 1), prior=(-2, 0))),
        ) for i, s in enumerate(SYMBOLS[:10])
    ]
    assert q._primary(rows+mirror)["enough"]
    assert not q._primary(rows+mirror[1:])["enough"]
    assert not q._primary([{**v, "held": False} for v in rows]+mirror)["enough"]
    assert not q._primary([{**v, "launch_years": [2021]} for v in rows]+mirror)["enough"]
    assert not q._primary([{**v, "day": date(2021, 1, 1)} for v in rows]+mirror)["enough"]
    with pytest.raises(ValueError, match="duplicate"):
        q.summarize([rows[0], rows[0]])


def test_peers_count_two_sided_groups_only_and_do_not_merge_historical_bank_names():
    rows = [
        _event(f"{side}{i}", year, 1, f"sector{i%3}", side, held=i != 0)
        for i in range(10) for year in (2021, 2022, 2023) for side in ("up", "down")
    ]
    sel = q._application(rows, "on_b")
    assert sel["available"]["possible_pairs"] == 30 and sel["available"]["enough"]
    assert not q._application(rows, "held")["available"]["enough"]
    assert not q._peers(rows[1:])["enough"]
    banks = [
        dict(v, industry=("银行Ⅱ", "申万-4801", "other")[int(v["industry"][-1])])
        for v in rows
    ]
    assert q._peers(banks)["possible_pairs"] == 30
    assert not q._peers(banks)["enough"]
    banks[0].update(industry="unknown", identity="label_conflict")
    assert q._peers(banks)["possible_pairs"] == 29
    separate = [dict(v, quarter=3) if v["direction"]["change"] == "down" else v for v in rows]
    assert q._peers(separate)["possible_pairs"] == 0
    for v in rows:
        if v["direction"]["change"] == "down":
            v["direction"] = q._direction(_item())
    assert q._application(rows, "on_b")["excluding_crossings"]["possible_pairs"] == 0


def _market(monkeypatch):
    symbols = [f"60{i:04d}.SH" for i in range(1, 139)]
    monkeypatch.setattr(q, "CODES", q._hash(symbols))
    rows = {
        (s, y, period): q.Quarter(s, y, period, "unavailable")
        for s in symbols for y in range(2020, 2027) for period in (1, 3)
    }
    rows.update(_rows(
        _item(day=DAYS[2]), _item(symbol=NEW, day=DAYS[2], batch_id=33, pdf_sha256="3"*64),
        _item(symbol=SYMBOLS[1], day=DAYS[0], batch_id=34, pdf_sha256="4"*64),
        _item(symbol=SYMBOLS[2], day=DAYS[-2], batch_id=35, pdf_sha256="5"*64),
    ))
    proof = dict(
        plan=q.PLAN, research_only=True, diagnostic_only=True,
        pit_verified=False, rows_sha256=q.projection_sha256(rows),
    )
    return SimpleNamespace(rows=rows, proof=proof)


def test_authenticated_market_rejects_missing_company_calendar_and_stale_hash(monkeypatch):
    market = _market(monkeypatch)
    receipt = q._hash(market.proof)
    assert q._projection(market, receipt) == receipt
    h = SimpleNamespace(days=DAYS, proof={"common_calendar": q.digest(DAYS)})
    with pytest.raises(ValueError, match="calendar"):
        q.schedule(h, market, market_sha256=receipt)
    monkeypatch.setattr(q.study.venue, "SAMPLE", len(DAYS))
    clock = q.schedule(h, market, market_sha256=receipt)
    assert clock["target"] == 1932 and clock["actual_actionable"] == 0
    assert clock["reconstructed_actionable"] == 3
    with pytest.raises(ValueError, match="provenance"):
        q._projection(market, "8"*64)
    market.rows[OLD, 2024, 3] = replace(market.rows[OLD, 2024, 3], day=DAYS[3])
    with pytest.raises(ValueError, match="provenance"):
        q._projection(market, receipt)
    market.rows.pop((OLD, 2020, 1))
    market.proof["rows_sha256"] = q.projection_sha256(market.rows)
    with pytest.raises(ValueError, match="grid"):
        q._projection(market, None)


def test_unchanged_h_and_staggered_coverage_identifies_first_valid_day(monkeypatch):
    """Exercise 20 continuous and 17 overlapping H groups using the actual account engine."""
    peer = q.peer
    batch, menus = _sample()
    market = _market(monkeypatch)
    for item in menus.values():
        item.close["value"] = ()
    for obj, name, value in (
        (q.study.venue, "SAMPLE", len(DAYS)), (peer, "STARTS", tuple(range(17))),
        (peer, "LENGTH", len(DAYS)-16),
    ):
        monkeypatch.setattr(obj, name, value)
    batch.proof.update(start=DAYS[0], end=DAYS[-1], sessions=len(DAYS), stock_universe="mock")
    h = SimpleNamespace(days=DAYS, funds=batch.funds)
    controls = []
    for offset in q.study.pairs.OFFSETS:
        for extra, stress in peer.LAYERS:
            setup = q.study.ledger.Setup(peer.HOLD, 60, offset, extra, stress)
            book = peer.base.Book(setup, h.funds, trace=not offset and not stress)
            for day in DAYS:
                book.step(batch.day(day), {peer.HOLD: menus[day]})
            controls.append(book.outcome(DAYS))
    original = q.encoded(dict(
        continuous=dict(accounts=controls), costs={}, batches=[batch.proof],
    ))

    def batches(history, required, **_):
        assert history is h and not required()
        yield batch

    monkeypatch.setattr(q.study.venue, "batches", batches)
    monkeypatch.setattr(peer, "_authenticated", lambda *_: (None, None))
    monkeypatch.setattr(q, "_starts", lambda _: {s: DAYS[0] for s, _, _ in market.rows})
    scope = peer._coverage(h, menus, DAYS, None, original, None)
    monkeypatch.setattr(peer, "SCOPE", peer.base.archives._canonical(scope))
    evidence = q.coverage(h, menus, original, scope, market, market_sha256=q._hash(market.proof))
    assert len(evidence["cohorts"]) == 37 and evidence["zero_return_screen"]
    assert evidence["trading_authorized"] is False
    assert not any(evidence["summary"]["eligible_for_separate_plan"].values())
    assert evidence["summary"] == q.encoded(q.summarize(evidence["events"]))
    assert len(evidence["events"]) == 1932
    sample = {x["symbol"]: x for x in evidence["events"] if x["status"] == "comparable"}
    assert sample[OLD]["held"] and not sample[OLD]["on_b"]
    assert sample[OLD]["continuous"] and sample[OLD]["staggered"]
    assert sample[NEW]["on_b"] and sample[NEW]["rank"] == 1
    # The launch one session later buys NEW, while the original start owns OLD.
    assert not sample[NEW]["continuous"] and sample[NEW]["staggered"]
    assert sample[SYMBOLS[1]]["open_today"] and not sample[SYMBOLS[1]]["held"]
    assert sample[SYMBOLS[2]]["censored"] and not sample[SYMBOLS[2]]["held"]
    assert evidence["summary"]["primary"]["held_deterioration"]["events"] == 2
    assert all(not {"equity", "final", "total", "sharpe", "drawdown"} & set(e)
               for e in evidence["events"])
