"""Asset-scoped daily proxies. All quotes, account archives and receipts here are synthetic."""

from copy import deepcopy
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from scripts.research import replay_mixed_scoped_sells as experiment
from tests.test_mixed_conditional_account import DAYS, PICKS, F, S, bar, launch, session
from tests.test_replay_mixed_followups import inputs

fixed = experiment.fixed


def both(m, day, close=True):
    bar(m, day, "9.50" if close else "9.20", opening=10, low="9.20")
    bar(m, day, ".95" if close else ".92", opening=1, low=".920", s=F, band=(".90", "1.10"))


def test_unchanged_budget_and_full_queue_never_use_stock_first_priority():
    args = inputs()
    base = experiment.breadth.queues(*args)
    actual = experiment.queues(*args)
    assert tuple(actual) == experiment.NAMES and len(actual) == 12
    for name in experiment.BUDGET_CONTROLS:
        assert actual[name] == base[name]
    assert actual["core_limit"] == actual["core_next"] == base["core"]
    assert actual["old"] == base["old"]
    for name in experiment.VARIANTS:
        assert actual[name] is actual["inc_combo"]
    for invalid in ("inc", "old_next", "inc_combo_next", "inc_stocks_limit", "inc_fund"):
        with pytest.raises(ValueError, match="unexpected"):
            launch(session(), invalid, book=experiment.Book)


def test_full_legacy_fingerprints_at_both_fees_and_settlements():
    # From the unmodified 3304d2c Book. Include the full trace and the old miss label.
    m = session(dividend=True)
    both(m, 1)
    both(m, 2, False)
    both(m, 3)
    checks = {
        "old": "889b05a471c665e0a2bc9255143346c3f941c8734231b686ab3c10cfce3ecbf4",
        "core": "08ebf63638a225ff57021cd1470f715e3937cfe78cb46a68df8906f750471378",
        "core_limit": "e212c3b4ca4ab959b0a9a14a8f28fcd4a67da9d1f1c94373c6212972f74c6b78",
        "core_next": "7a3bd51737d0ae65ed317644407e4d76b71e79852fd42ceec6652718c6b1c1bd",
    }
    for name in experiment.PRICE_CONTROLS:
        rows = [launch(
            m, name, 8, picks=PICKS, stress=stress, supplemental=s, book=experiment.Book,
        )[1] for s in (False, True) for stress in (False, True)]
        assert experiment.digest(rows) == checks[name]


@pytest.mark.parametrize("name", experiment.VARIANTS)
@pytest.mark.parametrize("stress", [False, True])
def test_one_stock_and_one_fund_both_touch_but_only_scoped_sales(name, stress):
    scope, mode = experiment.VARIANTS[name]
    m = session()
    both(m, 1)  # Entry day lows cannot create an exit.
    both(m, 2)
    bar(m, 3, "9.4", low="9.2", band=("8.55", "10.45"))
    bar(m, 3, ".94", low=".92", s=F, band=(".855", "1.045"))
    book, row = launch(m, name, 5, picks=PICKS, stress=stress, book=experiment.Book)
    monitored = {"all": {S, F}, "stock": {S}, "fund": {F}}[scope]
    c = row["condition"]
    assert c["scope"] == scope and c["new"] == 2
    assert c["armed"] == c["possible"] == c["attempts"] == c["filled"] == len(monitored)
    assert c["unmonitored"] == 3*(2-len(monitored))
    assert c["overlap"] == (len(monitored) if mode == "next" else 0)
    assert c["possible_stock"] == c["filled_stock"] == int(S in monitored)
    assert c["possible_fund"] == c["filled_fund"] == int(F in monitored)
    assert c["pending"] == c["missed"] == 0
    assert set(book.holdings) == {S, F}-monitored
    sales = [f for f in book.fills if f[3] < 0]
    assert len(sales) == len(monitored)
    assert all(f[1] == DAYS[2 if mode == "limit" else 3] for f in sales)
    assert all(f[5] == (D("9.2") if mode == "limit" else D("9.4"))/(10 if f[2] == F else 1)
               for f in sales)
    assert row["stock_pnl"]+row["fund_pnl"] == row["final"]-50000
    assert book.outcome(DAYS[:5]) == row


@pytest.mark.parametrize("mode", ["limit", "next"])
@pytest.mark.parametrize("scope", ["stock", "fund"])
@pytest.mark.parametrize("supplemental", [False, True])
def test_absent_monitored_asset_leaves_orders_shares_tax_and_cash_unchanged(
    mode, scope, supplemental, monkeypatch,
):
    m = session(dividend=True, ex=19)
    both(m, 2)
    picks = PICKS[:1] if scope == "fund" else PICKS[1:]
    args = dict(n=24, choices=lambda i: picks if i < 20 else (), supplemental=supplemental)
    original, control = launch(m, "inc_combo", book=fixed.sources.Book, **args)

    def unexpected(*_):
        raise AssertionError("excluded position looked up conditional prices")

    monkeypatch.setattr(fixed, "_evidence", unexpected)
    name = f"inc_{scope}_{mode}"
    updated, actual = launch(m, name, book=experiment.Book, **args)
    counts = actual.pop("condition")
    assert counts["positions"] == counts["unmonitored"] == 20
    assert counts["armed"] == counts["attempts"] == 0
    assert {**actual, "name": "inc_combo"} == control
    assert (updated.holdings, updated.cash, updated.log) == (
        original.holdings, original.cash, original.log,
    )
    if scope == "fund":
        assert actual["tax"] == 10
    else:
        assert actual["fund_paid"] > 0


def test_excluded_conversion_and_monitored_cash_dividend_cancel_dated_orders():
    m = session(dividend=True, convert=True, ex=4)
    bar(m, 3, 10, low=9)
    book, row = launch(m, "inc_stock_next", picks=PICKS, book=experiment.Book)
    c = row["condition"]
    assert c["possible"] == c["missed"] == c["action"] == 1
    assert c["reasons"] == {"action_or_halt": 1} and not c["retry"]
    assert row["splits"] == 1 and book.holdings[F] == 2*book.fills[1][3]
    assert row["stock_gross"] == 50 and not row["tax"]


@pytest.mark.parametrize("retain", [True, False])
def test_next_auction_and_retry_never_duplicate_a_regular_sale_or_resume_monitoring(retain):
    m = session()
    bar(m, 20, 10, low="9.2")
    bar(m, 21, 10, opening=9)
    bar(m, 22, 10, opening="9.5", low="9.2")
    book, row = launch(
        m, "inc_stock_next", 24, choices=lambda i: PICKS[:1] if retain or i < 20 else (),
        book=experiment.Book,
    )
    c = row["condition"]
    assert c["possible"] == c["retry"] == c["filled"] == 1
    assert c["overlap"] == c["attempts"] == 2
    assert len(book.log) == 3 and not book.pending and not book.holdings
    assert len(book.fills) == 2 and book.fills[-1][1] == DAYS[22]


def test_low_then_same_or_lower_close_neither_proves_absence_of_rebound_nor_fills():
    m = session()
    bar(m, 20, "9.20", opening="10", low="9.15").high = D(11)
    book, row = launch(m, "inc_all_limit", 21, book=experiment.Book)
    assert row["condition"]["reasons"] == {"close_not_above_trigger": 1}
    assert not row["condition"]["filled"] and not book.pending
    assert book.holdings[S] == book.fills[0][3]
    legacy = launch(m, "core_limit", 21, book=experiment.Book)[1]
    assert legacy["condition"]["reasons"] == {"no_rebound": 1}


def test_failed_accounts_have_no_partial_condition_summary_or_return():
    for name in experiment.VARIANTS:
        _, row = launch(session(terminate=True), name, picks=PICKS, book=experiment.Book)
        assert "blocked" in row and "condition" not in row and "final" not in row


def test_unmonitored_day_and_asset_misattribution_cannot_pass_the_count_identity():
    m = session()
    both(m, 2)
    book, _ = launch(m, "inc_fund_limit", 5, picks=PICKS, book=experiment.Book)
    book._counts["unmonitored"] -= 1
    with pytest.raises(ValueError, match="do not reconcile"):
        book.outcome(DAYS[:5])
    book._counts["unmonitored"] += 1
    book._counts["possible_stock"] += 1
    with pytest.raises(ValueError, match="scoped price"):
        book.outcome(DAYS[:5])


@pytest.fixture
def archived(monkeypatch):
    trial, origin = experiment.trial, experiment.origin
    h = Row(days=DAYS[:2], panel={d: {} for d in DAYS[:2]})
    selected, panel = {}, {"sealed": "synthetic"}
    proof = experiment._rules(h, panel)
    fields = ("data", "issuer", "capital", "fill_version", "book_version", "costs",
              "metrics", "pairs_version", "intervals", "offsets")

    def data(names, version, plan, universe):
        rows = [dict(
            name=k.name, interval=k.interval, offset=k.offset, supplemental=k.supplemental,
            stress=k.stress, orders_sha256="orders", fills_sha256="fills",
        ) for k in experiment.study.settings(names)]
        frame = dict(calendar_sha256="ok", accounts=rows)
        return dict(
            **dict.fromkeys(fields), version=version, plan=plan, continuous=frame,
            windows=[frame]*6, research_only=True, ex_post=True,
            batches=[dict(start="a", end="b", sessions=2, stock_universe=universe, marks="ok")],
        )

    prices = data(fixed.NAMES, trial.PRICES, trial.PLAN, "original")
    prices["rules"] = dict(selected=fixed.VERSION, rate="0.92")
    b = experiment.breadth
    budget = data(b.NAMES, b.VERSION, b.PLAN, "expanded")
    budget["rules"] = dict(counts_sha256=proof["counts_sha256"])
    live = data(experiment.NAMES, "base", "base", "expanded")

    def source(file, packed, body):
        assert (file, packed, body) == (
            experiment.PRICE_ARCHIVE, experiment.PRICE_PACKED, experiment.PRICE_BODY,
        )
        return prices

    def replay(history, *, names, queues, book_class, extra_stocks, progress, proof):
        assert history is h and extra_stocks is selected
        assert names == experiment.NAMES and queues is experiment.queues
        assert book_class is experiment.Book
        if progress:
            progress(2, DAYS[1], 0)
        return dict(live, rules=proof)

    monkeypatch.setattr(origin, "_open", source)
    monkeypatch.setattr(origin, "source", lambda: budget)
    monkeypatch.setattr(b, "PANEL", proof["panel_sha256"])
    monkeypatch.setattr(trial, "_verify_shortlists", lambda *_: None)
    monkeypatch.setattr(experiment.study, "replay", replay)
    return Row(controls=(prices, budget), live=live, args=(h, selected, panel))


def test_all_6720_legacy_controls_use_the_unchanged_two_sources(archived):
    before = deepcopy(archived.controls)
    result = experiment._run(*archived.args)
    assert archived.controls == before
    assert result["plan"] == "3304d2c" and not result["automatic_promotion"]
    rules = result["rules"]
    assert rules["primary"] == "inc_all_limit" and rules["baseline"] == "inc_combo"
    assert rules["interval"] == 60 and rules["rate"] == D(".92")
    assert rules["price_control"] == experiment.PRICE_BODY != rules["budget_control"]
    assert rules["variants"] == experiment.VARIANTS and not rules["intraday_verified"]
    for name in (*experiment.PRICE_CONTROLS, *experiment.BUDGET_CONTROLS):
        frame = deepcopy(archived.live["windows"][-1])
        archived.live["windows"][-1] = frame
        item = next(r for r in frame["accounts"] if r["name"] == name)
        item["orders_sha256"] = "changed"
        with pytest.raises(ValueError, match=name):
            experiment._run(*archived.args)
        item["orders_sha256"] = "orders"


@pytest.mark.parametrize("bad", ["rate", "costs", "first_batch", "marks", "width", "panel"])
def test_replay_rejects_changed_anchor_or_data(archived, bad):
    prices, budget = archived.controls
    if bad == "rate":
        prices["rules"]["rate"] = "0.93"
    if bad == "costs":
        prices["costs"] = "changed"
    if bad == "first_batch":
        budget["batches"][0]["stock_universe"] = "unknown"
    if bad == "marks":
        budget["batches"][0]["marks"] = "different"
    if bad == "width":
        budget["rules"]["counts_sha256"] = "different"

    def progress(*_):
        if bad == "panel":
            archived.args[2]["sealed"] = "changed"

    with pytest.raises(ValueError):
        experiment._run(*archived.args, progress=progress)
