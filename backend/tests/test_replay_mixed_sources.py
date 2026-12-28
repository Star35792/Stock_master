from collections import Counter
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from scripts.research import replay_mixed_sources as study
from tests.test_mixed_cash_account import DAYS, PICKS, F, S, environment


def candidates():
    rows = [
        [S, "bank", 1, None], ["601398.SH", "bank", 1, "0.2"],
        ["601988.SH", "bank", 1, "12"], ["600009.SH", "air", 1, "20"],
        ["000002.SZ", "housing", 0, "-0.1"],
    ]
    ids = {k: [] for k in study.ranks.STOCKS}
    ids.update(old=[0, 1, 4], low=[1, 2, 0, 4], sector=[2, 3, 4])
    funds = {
        F: Row(symbol=F, industry="半导体", momentum=D(".3"), volatility=D(".025"), z=D(2)),
    }
    return rows, ids, funds


def test_rank_within_each_arm_then_tie_break_and_keep_the_best_occurrence():
    result = study.queues(*candidates())
    names = {k: [p.symbol for p in v.picks] for k, v in result.items()}
    assert tuple(result) == study.NAMES
    assert names["core"] == [S, "601398.SH", F] == names["risk_core"]
    assert names["rank_only"] == ["601988.SH", F, "601398.SH", "600009.SH"]
    assert result["rank_only"].picks[0].source == "sector"
    assert names["trim"] == ["601988.SH", F, "601398.SH"]
    assert names["swap"] == [F, "601398.SH"]
    assert result["core_review"] is result["core"]
    assert result["fast_review"] is result["blend"]
    assert result["risk_core"].multipliers == {F: D(".4")}
    ordered = study.ranks.prioritize("blend", result["core"].picks, {F: 1200})
    assert ordered[0].symbol == F


@pytest.mark.parametrize("v", [D(0), D("-0.1"), D("NaN"), D("Infinity"), None, 1.0])
def test_panel_requires_valid_daily_risk(v):
    rows, ids, funds = candidates()
    funds[F].volatility = v
    with pytest.raises(ValueError, match="invalid volatility"):
        study.queues(rows, ids, funds)


@pytest.mark.parametrize("v", [0, D(0), D("NaN"), D("1.01"), D(-1)])
def test_multiplier_cannot_overallocate_or_cancel_a_seat(v):
    market = environment().day(DAYS[0])
    with pytest.raises(ValueError, match="seat multiplier"):
        study.orders.targets(
            market, "blend", PICKS, {}, D(50000), False, Counter(), multipliers={F: v},
        )


def launch(name, *, start=0, interval=60, first=PICKS, keep=(), convert=False, cap=None):
    batch = environment(convert=convert)
    batch.inputs.quotes[S, DAYS[21]].open = D(9)
    book = study.Book(
        study.ledger.Setup(name, interval, start, False, False), batch.funds, trace=True,
    )
    for i, d in enumerate(DAYS):
        chosen = first if i-start < 20 else keep
        book.step(batch.day(d), {name: study.Choices(tuple(chosen), cap)})
    return book, book.outcome(DAYS)


def test_interim_exit_only_does_not_fill_an_empty_seat_and_retries_a_failed_sale():
    book, r = launch("core_review", first=PICKS[:1], keep=PICKS[1:])
    assert not book.holdings and r["trades"] == 2
    assert r["audit"]["decisions"] == r["audit"]["reviews"] == 1
    assert r["audit"]["review_exit_targets"] == 1 and r["audit"]["reject_limit_down"] == 1
    assert [f[1:3] for f in book.fills] == [(DAYS[1], S), (DAYS[22], S)]
    assert r["tax"] == 10 and r["fees"]["commission"] == 10
    assert book.fills[-1][-1] is True


def test_interim_keeps_exact_shares_and_conversion_invalidates_exit():
    book, r = launch("fast_review", keep=PICKS[1:])
    assert book.holdings == {F: book.fills[1][3]}
    assert r["audit"]["review_exit_targets"] == 1
    book, r = launch("fast_review", first=PICKS[1:], convert=True)
    assert r["trades"] == 1 and book.holdings == {F: 2*book.fills[0][3]}
    assert r["audit"]["reject_action_or_halt"] == r["splits"] == 1


def test_delay_means_elapsed_sessions_and_20_day_rebalances_match():
    book, r = launch("core_review", start=3)
    # Delayed entry coincides with the stock's ex-date. Only the ETF is sellable.
    assert r["audit"]["reject_action_or_halt"] == 1
    assert r["audit"]["reviews"] == 1 and r["pending"] == 1
    assert book.pending[0].symbol == F and book.pending[0].quantity == -book.holdings[F]
    assert all(o.signal == DAYS[23] for o in book.pending)
    for name in ("core", "blend"):
        other = "core_review" if name == "core" else "fast_review"
        a, b = [launch(n, interval=20)[1] for n in (name, other)]
        assert a == {**b, "name": name} and "reviews" not in a["audit"]


def test_risk_only_reduces_fund_units_and_does_not_reallocate_to_stocks():
    old, _ = launch("core")
    risk, _ = launch("risk_core", cap={F: D(".4")})
    assert old.holdings[S] == risk.holdings[S]
    assert 0 < risk.holdings[F] < old.holdings[F] and risk.holdings[F] % 100 == 0
    assert risk.cash > old.cash


def test_control_validation_includes_blocked_and_trace_content():
    fields = ("data", "issuer", "capital", "fill_version", "book_version", "costs",
              "metrics", "pairs_version", "intervals", "offsets")
    base = dict.fromkeys(fields)
    data = [dict(name=k.name, interval=k.interval, blocked=str(k.offset))
            for k in study.study.settings(study.NAMES)]
    window = dict(calendar_sha256="calendar", accounts=data)
    values = dict(**base, continuous=window, windows=[window]*6)
    study.verify(values, values)
    changed = [dict(r) for r in data]
    changed[0]["blocked"] = "another event"
    source = dict(**values)
    source["continuous"] = dict(window, accounts=changed)
    with pytest.raises(ValueError, match="non-reproducible control"):
        study.verify(values, source)
    changed[0] = data[0]
    next(r for r in changed if r["name"] == "blend")["trace"] = {"day": 2}
    with pytest.raises(ValueError, match="non-reproducible control"):
        study.verify(values, source)
