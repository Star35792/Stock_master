from copy import deepcopy
from dataclasses import replace
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from scripts.research import replay_mixed_followups as trial
from tests.test_mixed_cash_account import DAYS, PICKS, F, S, environment


def inputs():
    ids = {name: [] for name in trial.second.ranks.STOCKS}
    ids["old"] = [0]
    rows = [(S, "bank", 1, ".2")]
    funds = {F: Row(symbol=F, industry="半导体", z=D(1), momentum=D(".4"), volatility=D(".01"))}
    extra = {k: (replace(PICKS[0], source=k, z=D(-1)),) for k in trial.ARMS}
    extra["base"] = ()
    return rows, ids, funds, extra


def test_lagged_trend_may_keep_a_stock_with_negative_current_return():
    all_inputs = inputs()
    candidates = trial.queues(*all_inputs)
    assert tuple(candidates) == (*trial.ANCHORS, *trial.ARMS)
    assert candidates["lag"].picks[0].z < 0
    assert [p.symbol for p in candidates["base"].picks] == [F]
    assert [p.symbol for p in candidates["old"].picks] == [S]
    for name in ("rev", "rev_now", "lag", "core"):
        assert [p.symbol for p in candidates[name].picks] == [S, F]
    initial = trial.second.queues(*all_inputs[:3])
    assert all(candidates[n] == initial[n] for n in trial.ANCHORS)


def test_new_pool_can_only_change_the_current_days_own_candidates():
    rows, ids, funds, extra = inputs()
    first = trial.queues(rows, ids, funds, extra)
    extra["lag"] = ()
    assert first["lag"].picks[0].symbol == S
    assert trial.queues(rows, ids, funds, extra)["lag"].picks[0].symbol == F
    extra["lag"] = (replace(PICKS[0], source="lag"),)*2
    with pytest.raises(ValueError, match="short list"):
        trial.queues(rows, ids, funds, extra)
    extra.pop("lag")
    with pytest.raises(ValueError, match="reordered"):
        trial.queues(rows, ids, funds, extra)


def test_market_rechecks_permission_and_industry_for_every_extra_symbol():
    extra = inputs()[-1]
    batch = environment()
    assert trial.study._eligible(batch.day(DAYS[0]), extra) == extra
    extra["tail"] = (replace(PICKS[0], source="tail", industry="changed"),)
    with pytest.raises(ValueError, match="conflicting"):
        trial.study._eligible(batch.day(DAYS[0]), extra)
    batch.policy.status[S, DAYS[0]] = "st"
    with pytest.raises(ValueError, match="status"):
        trial.study._eligible(batch.day(DAYS[0]), inputs()[-1])
    with pytest.raises(ValueError, match="status"):
        trial.study._eligible(batch.day(DAYS[0]), {"rev": (PICKS[1],)})


def test_sealed_projections_and_calendar_are_mandatory():
    digest = trial.stock.digest
    rows = inputs()[-1]
    days = DAYS[:2]
    selected = {d: rows.copy() for d in days}
    h = Row(days=days, proof={"days": len(days)})
    proof = dict(
        sessions=2, version=trial.stock.VERSION,
        panel=dict(
            version=trial.stock.panel.VERSION, inputs_sha256=digest(h.proof),
            calendar_sha256=digest(days),
        ),
        arms={k: {"after_sha256": digest([
            (d, digest(trial.stock._projection(rows[k]))) for d in days
        ])} for k in trial.ARMS}, daily=days, daily_sha256=digest(days),
    )
    trial._verify_shortlists(h, selected, proof)
    selected[days[1]]["rev"] = ()
    with pytest.raises(ValueError, match="changed short list"):
        trial._verify_shortlists(h, selected, proof)
    with pytest.raises(ValueError, match="unverified"):
        trial._verify_shortlists(h, dict(reversed(selected.items())), proof)


def test_both_control_groups_and_all_seven_windows_match_down_to_the_fill():
    fields = ("data", "issuer", "capital", "fill_version", "book_version", "costs",
              "metrics", "pairs_version", "intervals", "offsets")
    rows = [dict(name=k.name, interval=k.interval, fills_sha256="fill")
            for k in trial.study.settings(trial.ANCHORS)]
    w = dict(calendar_sha256="ok", accounts=rows)
    first = dict(**dict.fromkeys(fields), continuous=w, windows=[w]*6)
    second = deepcopy(first)
    trial.check(second, first)
    second["windows"][-1]["accounts"][-1]["fills_sha256"] = "drift"
    with pytest.raises(ValueError, match="core"):
        trial.check(second, first)
    second = dict(first, costs={"commission": 100})
    with pytest.raises(ValueError, match="costs"):
        trial.check(second, first)
    with pytest.raises(ValueError, match="missing"):
        trial.check(dict(first, windows=[w]*5), first)
