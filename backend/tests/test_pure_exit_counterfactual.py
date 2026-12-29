"""Synthetic signals and closed stock books only, with no external sources."""

import json
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from app.backtest.stock_scenario import ExDateEvent
from scripts.research import pure_exit_counterfactual as x
from tests.test_annual_peer_selection import DAY, A, B, _market
from tests.test_replay_disclosed_stock import _menus

base, study = x.base, x.study


def _fixture(problem=""):
    days = [DAY+timedelta(days=i) for i in range(70)]
    batch = _market(days)
    menus = _menus(days, (A, B), drop=True)
    menus[days[6]].close.trends[B] = (D("-0.05"), D("-0.08"))
    batch.inputs.quotes[B, days[26]].close = D(9)
    batch.inputs.quotes[B, days[66]].close = D(11)
    if problem == "reject":
        batch.inputs.quotes[B, days[7]].open = D(9)
    if problem == "pending":
        for day in days[7:27]:
            batch.inputs.quotes[B, day].open = D(9)
    if problem == "rights":
        action = ExDateEvent(D(), D(), "unsupported", (D(".2"), D(5)))
        batch.inputs.events[days[11]] = {B: action}
    if problem == "suspended":
        halted = frozenset({(B, days[7]), (B, days[8])})
        batch.inputs.suspended_days = halted
        batch = replace(batch, confirmed_halts=halted)
    return days, batch, menus


def _books(batch):
    return {
        (0, k): base.Book(
            study.ledger.Setup(x.NAME, 60, 0, *v), batch.funds, trace=not v[1],
        ) for k, v in x.CASES.items()
    }


def _rows(days, batch, menus):
    books = _books(batch)
    for day in days:
        market = batch.day(day)
        for book in books.values():
            book.step(market, {x.NAME: menus[day]})
    return {k: x.encoded(b.outcome(days)) for k, b in books.items()}


def _run(problem="", *, callback=None):
    days, batch, menus = _fixture(problem)
    rows = _rows(days, batch, menus)
    plan = x._schedule(rows, list(map(str, days)))
    event, = plan["events"]
    assert event["signal"] == str(days[6])
    book = _books(batch)[0, "strict_base"]
    observations = {}
    for i, day in enumerate(days):
        market = batch.day(day)
        book.step(market, {x.NAME: menus[day]})
        if i == 6:
            trial = x._Trial(book, event)
            if callback:
                callback(trial, book, event)
        elif i > 6:
            trial.step(market)
            if i-6 in x.HORIZONS:
                observations[i-6] = trial.observe(days[6:i+1])
    assert x.encoded(book.outcome(days)) == rows[0, "strict_base"]
    return observations


def test_sell_and_keep_use_identical_opening_holdings_actual_tax_and_no_terminal_sale():
    def check(trial, book, event):
        assert trial.start["value"] == D(5000)
        assert event["entry"][2:] == [B, 500, "10"]
        assert trial.sell.pending == book.pending and not trial.keep.pending
        assert trial.sell.stocks.tax.positions == trial.keep.stocks.tax.positions == book.holdings
        assert trial.keep.stocks.tax is not trial.sell.stocks.tax
        assert trial.keep.holdings is not book.holdings
        assert trial.sell.active.live[B] is not book.active.live[B]

    metrics = _run(callback=check)
    early, late = metrics[20], metrics[60]
    assert early["filled"] == (DAY+timedelta(days=7), D(10))
    assert early["gross"] == D("0.10") and late["gross"] == D("-0.10")
    assert early["direct"] == (D(500)-early["fee_delta"]-D(10))/D(5000)
    assert early["drawdown"] > 0 and early["avoided"] == early["direct"]
    assert early["sale"]["tax"] == early["hold"]["pending_tax"] == 10
    assert early["hold"]["tax"] == early["hold"]["fees"] == 0
    assert late["foregone"] == -late["direct"] and late["direct"] < late["gross"]
    assert late["hold"]["pending_tax"] == 5 and late["hold"]["tax"] == 0
    assert late["rejected"] == 0 and late["attempts"] == 1 and late["stamp"] > 0


@pytest.mark.parametrize("problem", ["reject", "pending", "suspended"])
def test_real_rejections_and_suspension_do_not_create_early_proceeds(problem):
    outcomes = _run(problem)
    early, late = outcomes[20], outcomes[60]
    assert early["rejected"] >= 1 and late["filled"]
    if problem == "pending":
        assert early["pending"] and not early["filled"]
        assert early["direct"] == early["gross"] == early["avoided"] == early["foregone"] == 0
        assert early["sale"] == early["hold"]
    elif problem == "suspended":
        assert early["deferred"] >= 1 and early["filled"][0] >= DAY+timedelta(days=10)
    else:
        assert early["filled"][0] == DAY+timedelta(days=8) and early["attempts"] == 2


def test_unresolved_rights_on_the_held_stock_block_the_pair():
    for record in _run("rights").values():
        assert "blocked" in record["hold"] and "blocked" not in record["sale"]
        assert "direct" not in record


def test_conflicting_order_or_non_target_holding_is_not_silently_accepted():
    def change(trial, *_):
        trial.actual["reason"] = "unknown"

    with pytest.raises(ValueError, match="original exit execution"):
        _run(callback=change)


@dataclass(frozen=True)
class _Issuer:
    sha256: str = study.PRICE_PROOF


def _offline(monkeypatch, problem=""):
    days, batch, menus = _fixture(problem)
    rows = _rows(days, batch, menus)
    source = dict(
        data=dict(funds=batch.funds.sha256),
        costs=x.encoded([m.contract() for m in base.orders.HUAXIN]),
        issuer=asdict(_Issuer()), book_version=study.ledger.VERSION,
        fill_version=base.orders.VERSION,
    )
    h = Row(
        funds=batch.funds, days=days, proof=source["data"].copy(),
        tape=dict.fromkeys(days, ((), dict.fromkeys(study.ranks.STOCKS, ()))),
        verify_derived=lambda: None, verify=lambda: None,
    )
    original_source = x._source
    monkeypatch.setattr(base, "PANEL", x.digest(x.rights._panel(days, h, menus)))
    monkeypatch.setattr(x, "BODY", x._hash(source))
    monkeypatch.setattr(study.distribution, "load_distribution", _Issuer)

    def short_archive(archive):
        # The real source contract authenticates 80 accounts on a 1,440-day calendar.
        if archive == source:
            return rows, list(map(str, days))
        return original_source(archive)

    def batches(history, required, *, start, distribution, extra_stocks):
        assert history is h and start == days[0] and distribution.sha256 == study.PRICE_PROOF
        assert extra_stocks is menus and not required()
        yield replace(batch, days=days[:7], proof=dict(segment=1))
        assert required() == {A, B}
        yield replace(batch, days=days[7:26], proof=dict(segment=2))
        assert required() == {A, B}
        yield replace(batch, days=days[26:67], proof=dict(segment=3))
        assert required() == {A}
        yield replace(batch, days=days[67:], proof=dict(segment=4))

    monkeypatch.setattr(x, "_source", short_archive)
    monkeypatch.setattr(study.venue, "batches", batches)
    return h, menus, source, rows


@pytest.mark.parametrize("problem", ["", "rights"])
def test_real_four_case_books_reconcile_through_a_cross_batch_exit(monkeypatch, problem):
    h, menus, source, _ = _offline(monkeypatch, problem)
    progress = []
    output = x.diagnose(h, menus, source, progress=lambda *args: progress.append(args))
    assert [v[2] for v in progress] == [1, 1, 0, 0]
    assert output["status"] == "insufficient_evidence" and output["pit_verified"] is False
    assert output["records_sha256"] == x.digest(output["records"])
    assert output["events_sha256"] == x.digest(output["events"])
    assert output == json.loads(json.dumps(output))
    for horizon in ("20", "60"):
        coverage = output["summary"][horizon]["coverage"]
        assert coverage["common"] == int(not problem)
        assert coverage["planned"] == coverage["mature"] == 1
        assert coverage["complete_by_settlement"]["strict"] == int(not problem)
        assert bool(coverage["blocked_legs"]) == bool(problem)
    if not problem:
        values = output["summary"]["60"]["scenarios"]
        assert D(values["strict_stress"]["metrics"]["direct"]["mean"]) < D(
            values["strict_base"]["metrics"]["direct"]["mean"]
        )


def test_false_tariff_or_original_path_changes_abort(monkeypatch):
    h, menus, source, rows = _offline(monkeypatch)
    old = source["costs"]
    source["costs"] = []
    with pytest.raises(ValueError, match="personal fees"):
        x.diagnose(h, menus, source)
    source["costs"] = old
    rows[0, "strict_base"]["cash"] = "1.00"
    with pytest.raises(ValueError, match="changed original exit book"):
        x.diagnose(h, menus, source)


def test_unsealed_source_and_wrong_json_body_rejected_before_market_access():
    value = dict(plan="未经认证", years=[1, 2], rates=dict(cny="12.00"))
    assert x._hash(value) == base.archives._canonical(value)
    with pytest.raises(ValueError, match="sealed first-round"):
        x.schedule(value)


def test_selection_is_signal_time_only_same_lot_same_start_and_nonoverlapping():
    dates = [str(DAY+timedelta(days=i)) for i in range(151)]
    signals = [(5, A), (65, A), (69, A), (80, A), (80, B), (130, A), (149, B)]
    exits = [dict(symbol=s, signal=dates[i], reason="break") for i, s in signals]
    buys = [[dates[i-2], dates[i-1], s, 500, "10.00"] for i, s in signals]
    rows = {
        (o, k): dict(journal=dict(entries=deepcopy(buys), exits=deepcopy(exits)))
        for o in (0, 3) for k in x.CASES
    }
    rows[0, "strict_stress"]["journal"]["entries"][0][3] = 400
    records = x._schedule(rows, dates)
    assert [e["index"] for e in records["events"]] == [5, 69, 130, 149]
    assert [e["offset"] for e in records["events"]] == [3, 0, 0, 0]
    assert records["counts"]["mature"] == {"20": 3, "60": 2}
    assert records["counts"]["overlap"] == 1
    assert records["counts"]["single_new_exit"] == 5
    for row in rows.values():
        for signal in row["journal"]["exits"]:
            signal.update(filled=None, orders=[["future"]], deferred=[dates[-1]])
    assert x._schedule(rows, dates) == records
    del rows[3, "strict_base"]
    assert x._schedule(rows, dates)["events"][0]["index"] == 65


def _statistics():
    events, records = [], []
    for i, (day, delta) in enumerate([
        ("2021-01-01", "1"), ("2021-01-01", "3"), ("2021-01-02", "5"),
        ("2022-01-01", "4"), ("2023-01-01", "1.5"),
    ]):
        events.append(dict(
            signal=day, symbol=f"60000{i}.SH", offset=i*3, through={"60": "observed"},
        ))
        paired = {
            k: dict(
                direct=D(delta), account=D(delta), drawdown=D(1), gross=D(delta),
                avoided=D(2), foregone=D(3), fee_delta=D(1), tax_delta=D(), filled=True,
                rejected=0, deferred=0, pending=False, sale={}, hold={},
            ) for k in x.CASES
        }
        records.append(dict(
            event_index=i, start=dict.fromkeys(x.CASES), observations={"60": paired},
        ))
    return events, records


def test_annual_and_daily_weighting_and_one_stress_account_breaking_common_support():
    events, records = _statistics()
    result = x._horizon(events, records, 60)
    assert x._status(result) == "positive_historical_exit_diagnostic_only"
    metric = result["scenarios"]["strict_base"]["metrics"]["direct"]
    assert metric["yearly"] == {"2021": D("3.5"), "2022": D(4), "2023": D("1.5")}
    assert metric["mean"] == 3 and metric["median"] == 3
    assert metric["leave_year"]["2021"] == D("2.75")
    records[-1]["observations"]["60"]["strict_stress"] = dict(
        hold=dict(blocked="unverified action"), sale={},
    )
    result = x._horizon(events, records, 60)
    assert x._status(result) == "insufficient_evidence"
    assert result["coverage"]["common"] == 4
    assert result["coverage"]["complete_by_settlement"] == {"strict": 4, "supplemental": 5}
    assert result["scenarios"]["supplemental_base"]["events"] == 4
    del records[0]["observations"]["60"]["strict_base"]
    with pytest.raises(ValueError, match="missing exit cost"):
        x._horizon(events, records, 60)


def test_a_single_influential_company_or_weak_cost_layer_cannot_pass():
    events, records = _statistics()
    events[0]["symbol"] = events[3]["symbol"] = events[4]["symbol"] = A
    for i in (1, 2):
        records[i]["observations"]["60"]["strict_stress"]["direct"] = D(-1)
    assert x._status(x._horizon(events, records, 60)) == "unstable_benefit"
    records[4]["observations"]["60"]["supplemental_base"]["drawdown"] = D(-2)
    assert x._status(x._horizon(events, records, 60)) == "no_joint_benefit"


def test_right_censoring_does_not_offset_missing_or_interrupted_returns():
    events, records = _statistics()
    events[-1]["through"]["60"] = None
    with pytest.raises(ValueError, match="right-censoring"):
        x._horizon(events, records, 60)
    records[-1]["observations"].clear()
    result = x._horizon(events, records, 60)
    assert result["coverage"]["tail"] == 1 and result["coverage"]["mature"] == 4
    assert result["coverage"]["common"] == 4 and not result["coverage"]["blocked_legs"]
