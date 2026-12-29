"""Pure-stock menus on the miniature rights market, with the real reservation and tax ledgers."""

from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import timedelta
from decimal import Decimal as D

import pytest

from scripts.research import (
    compare_mixed_costs as costs,
    compare_pure_stock as comparison,
    pure_stock_selection as selection,
    replay_mixed_policy_rights as policy,
    replay_pure_rights as pure,
    replay_pure_stock as runner,
)
from tests.test_mixed_stock_actions import UNKNOWN
from tests.test_replay_mixed_declined_rights import (
    case as market_fixture,
    encoded,
    proofs as issuer_fixture,
)

case, proofs = market_fixture, issuer_fixture
first, replay, digest = policy.first, policy.replay, policy.digest
settings = first.settings
RANK_NAMES = first.ranks.NAMES
NAMES = ("old", "inc_stocks", "exit_hold")


@dataclass
class Menu:
    day: object
    old: tuple
    close: selection.Close
    previous: frozenset | None = None

    def values(self):
        return (self.old, *self.close.values())


class Book(first.ledger.Book):
    tariffs = first.orders.HUAXIN

    def decision(self, market, candidates, equity):
        cfg = self.setup
        if len(self.days)-1 != cfg.offset:
            return None
        return first.orders.targets(
            market, "old", candidates[cfg.name], self.holdings, equity, cfg.stress,
            self.audit, tariffs=self.tariffs,
        )

    def rights_prefix(self):
        return dict(review=len(self.days)) if self.setup.name == "exit_hold" else None

    def outcome(self, expected):
        row = super().outcome(expected)
        if "blocked" not in row:
            row.update(
                execution_sha256=costs.execution_sha256(self.fills),
                holdings_sha256=costs.holdings_sha256(self.holdings),
            )
        return row


def queues(rows, ranks, funds, menu):
    return dict.fromkeys(NAMES, menu.old)


def _span(case, days, *, names=NAMES, book_class=Book, candidates=queues):
    h = case.h
    books = first.accounts(h, names, trace=True, book_class=book_class)
    for day in days:
        market = next(b for b in case.batches if day in b.days).day(day)
        options = candidates(*h.tape[day], h.panel[day], case.menus[day])
        for book in books:
            book.step(market, options)
    return first.summarize(books, days, names)


@pytest.fixture
def study(case, monkeypatch):
    monkeypatch.setattr(first.pairs, "INTERVALS", (20,))
    monkeypatch.setattr(first.pairs, "OFFSETS", (0, 3))
    monkeypatch.setattr(first, "settings", settings)
    h, days = case.h, case.days
    empty = dict.fromkeys(first.ranks.STOCKS, ())
    eligible = [(case.s, "bank", 1, "1")], dict(empty, old=(0,))
    h.tape = {d: ([], empty) if d in case.p.suspended_days else eligible for d in days}
    h.proof["common_calendar"] = digest(days)
    monkeypatch.setattr(comparison.panel, "INPUT_SHA", digest(h.proof))
    closes = {
        d: selection.Close(dict.fromkeys(selection.ARMS, ()), {}, {}, 0, 0, 0, digest([d]))
        for d in days
    }
    menus = {d: Menu(d, first.ranks._stocks(*h.tape[d])["old"], closes[d]) for d in days}
    source = replay.venue.batches

    def batches(h, required, *, start, distribution, extra_stocks):
        assert extra_stocks is menus
        yield from source(h, required, start=start, distribution=distribution)

    monkeypatch.setattr(replay.venue, "batches", batches)

    case.menus = menus
    proof = selection.evidence(days, closes)
    rules = dict(
        plan=comparison.PLAN, tariff="huaxin", baseline="inc_stocks", primary="exit_hold",
        positions=runner.positions.VERSION, signals=runner.signals.VERSION,
        signal_plan=runner.signals.PLAN, signal_primary="exit_hold",
        exits=dict(exit_hold=runner.signals.contract()["exit_hold"]),
        panel=proof, panel_sha256=digest(proof),
    )
    case.original = encoded(dict(
        case.result, **policy.FLAGS, version=comparison.SOURCE, plan=rules["plan"], rules=rules,
        automatic_promotion=False, names=NAMES, data=h.proof, intervals=first.pairs.INTERVALS,
        offsets=first.pairs.OFFSETS, costs=[m.contract() for m in Book.tariffs],
        continuous=_span(case, days), windows=[_span(case, days[:10]), _span(case, days[10:])],
    ))
    case.args = case.original, h, menus, Book, queues
    return case


def test_only_verified_strict_interruptions_are_replaced_offline(study, monkeypatch):
    source = deepcopy(study.original)
    updates = []
    sidecar = pure.recover(*study.args, progress=lambda *args: updates.append(args))
    assert study.calls == ["verified", "verified"]
    assert [v[0] for v in updates] == [4, 13, 20]
    assert sidecar == encoded(sidecar)
    assert sidecar["source_sha256"] == policy.archive._canonical(source)
    assert sidecar["counts"]["by_name"] == dict.fromkeys(NAMES, 4)
    assert sidecar["counts"]["by_window"] == [6, 6, 0]
    assert sidecar["completed"] == sidecar["affected"] == sidecar["verified_declines"] == 12
    assert all("trace" not in row["outcome"] for row in sidecar["rows"])
    monkeypatch.setattr(policy.issuer, "load_rights", lambda: pytest.fail("offline only"))
    derived = policy.apply(study.original, sidecar)
    assert study.original == source and not derived["automatic_promotion"]
    assert derived["windows"][1] == source["windows"][1]
    for a, b in zip(
        source["continuous"]["accounts"], derived["continuous"]["accounts"], strict=True,
    ):
        if "blocked" in a:
            assert not a["supplemental"] and b["declined"] == 1
            assert D(b["fees"]["commission"]) == 1
        else:
            assert a == b
    windows = [derived["continuous"], *derived["windows"]]
    comparison._check_scenario(windows, derived["non_subscription"])


def test_real_policy_books_preserve_exit_evidence_and_retry_rejected_orders(study, monkeypatch):
    # Offer one name on the first close. It is bought on the record date.
    # The negative trend and cut in cash distributions first appear on the ex-date.
    monkeypatch.setattr(first.ranks, "NAMES", RANK_NAMES)
    days = study.days
    for d, menu in study.menus.items():
        choices = dict.fromkeys(selection.ARMS, ())
        if d == days[0]:
            for arm in selection.ARMS:
                if arm != "fragile":
                    choices[arm] = (replace(menu.old[0], source=arm),)
        bad = d >= study.p.ex_date
        watch = selection.Watch(
            None, D(1), D(1), 0, 0, None, "bank", None, None,
            (D(1), D(1), D("0.5") if bad else D(1)), None, None,
        )
        close = replace(
            menu.close, eligible=1, queues=choices, trends={study.s: (D(-1 if bad else 1),)*2},
            watch={study.s: watch},
        )
        study.menus[d] = runner.Menu(d, menu.old, close, None)
    panel = selection.evidence(days, {d: menu.close for d, menu in study.menus.items()})
    options = dict(names=runner.NAMES, book_class=runner.Book, candidates=runner.queues)
    source = encoded(dict(
        study.original, rules=runner.rules(panel, {}), names=runner.NAMES,
        continuous=_span(study, days, **options),
        windows=[_span(study, ds, **options) for ds in (days[:10], days[10:])],
    ))
    args = source, study.h, study.menus, runner.Book, runner.queues
    report = pure.recover(*args)
    assert report["affected"] == report["completed"]
    assert all(report["counts"]["by_name"][name] == 4 for name in ("exit_hold", "exit_thesis"))
    derived = policy.apply(source, encoded(report))
    rows = {
        r["name"]: r for r in derived["continuous"]["accounts"]
        if not r["offset"] and not r["stress"] and not r["supplemental"]
    }
    assert rows["exit_hold"]["journal"]["exits"] == []
    for name, reason in [("exit_break", "break"), ("exit_thesis", "cut")]:
        row = rows[name]
        assert row["declined"] == row["audit"]["exit_fills"] == 1
        event, = row["journal"]["exits"]
        assert event["reason"] == reason and event["signal"] == str(study.p.ex_date)
        # Ex-date close 9 implies a first sell limit of 8.10, below this
        # fixture's next open band [9, 11]. The signal must survive rejection.
        i = days.index(study.p.ex_date)
        assert event["orders"][0][3:] == [str(days[i+1]), "limit_outside_band"]
        assert event["orders"][1][0] == str(days[i+1])
        assert event["filled"][0] == str(days[i+2])
    source["rules"]["exits"]["exit_break"]["sell"] = "hold"
    with pytest.raises(ValueError, match="exit policy"):
        pure.recover(*args)


def test_lag_is_income_membership_from_exactly_twenty_sessions_ago(study):
    days = [*study.days, study.days[-1]+timedelta(days=1)]
    menus = study.menus
    first_day = menus[days[0]]
    study.h.tape[days[-1]] = study.h.tape[days[0]]
    menus[days[-1]] = replace(first_day, day=days[-1], previous=frozenset({study.s}))
    pick = replace(first_day.old[0], source="income")
    watch = selection.Watch(None, D(1), D(1), 0, 0, None, "bank", None, None, None, None, None)
    first_day.close = replace(
        first_day.close, eligible=1, queues=dict(first_day.close, income=(pick,)),
    )
    for menu in menus.values():
        menu.close = replace(
            menu.close, trends={study.s: (None, None)},
            watch={study.s: watch if menu is first_day else None},
        )
    assert pure._panel(days, study.h, menus)["counts"]["income"] == 1
    menus[days[-1]].previous = frozenset()
    with pytest.raises(ValueError, match="income history"):
        pure._panel(days, study.h, menus)


def test_no_verified_first_interruptions_skip_market_and_preserve_rows(study):
    for win in [study.original["continuous"], *study.original["windows"]]:
        for row in win["accounts"]:
            if "blocked" in row:
                row["blocked"] = "unsupported succession"
        summary = first.pairs.describe(win["accounts"], names=NAMES)
        win.update({k: encoded(summary[k]) for k in ("groups", "blocks", "pairs")})
    report = pure.recover(*study.args)
    assert report["affected"] == report["completed"] == 0
    assert report["rows"] == report["batches"] == study.carried == []
    result = policy.apply(study.original, report)
    assert result["continuous"] == study.original["continuous"]
    assert result["windows"] == study.original["windows"]


@pytest.mark.parametrize("bad", [
    "panel", "issuer", "funds", "book", "prefix", "legacy", "calendar", "day",
    "old", "previous", "close", "strict", "supplement", "etf", "promotion", "derived",
])
def test_untrusted_inputs_stop_before_market_playback(study, bad, monkeypatch):
    original = study.original
    menu = study.menus[study.days[0]]
    accounts = original["continuous"]["accounts"]
    if bad == "panel":
        rules = original["rules"]
        rules["panel"]["eligible"] += 1
        rules["panel_sha256"] = digest(rules["panel"])
    elif bad == "issuer":
        original["issuer"]["price"] = "123"
    elif bad == "funds":
        study.h.funds.sha256 = "drift"
    elif bad == "book":
        monkeypatch.setattr(Book, "tariffs", first.orders.TARIFFS)
    elif bad == "prefix":
        monkeypatch.setattr(Book, "rights_prefix", None)
    elif bad == "legacy":
        original["rules"]["tariff"] = "legacy"
    elif bad == "calendar":
        del study.menus[study.days[-1]]
    elif bad == "day":
        menu.day = study.days[1]
    elif bad == "old":
        menu.old = ()
    elif bad == "previous":
        menu.previous = frozenset()
    elif bad == "close":
        menu.close = replace(menu.close, inputs_sha256=digest("other"))
    elif bad == "strict":
        accounts[0]["completed_closes"] -= 1
    elif bad == "supplement":
        accounts[0]["supplemental"] = True
    elif bad == "etf":
        accounts[2]["fund_paid"] = "1"
    elif bad == "promotion":
        original["automatic_promotion"] = True
    else:
        original["non_subscription"] = {}
    with pytest.raises(ValueError):
        pure.recover(*study.args)
    assert not study.carried


def test_twins_compare_policy_state_and_preserve_later_unresolved_events(study, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(Book, "rights_prefix", lambda b: dict(
            sell_pending=b.setup.name == "exit_hold" and isinstance(b.stocks, replay.rights.Ledger),
        ))
        with pytest.raises(ValueError, match="diverged before"):
            pure.recover(*study.args)
    study.data.events[study.days[11]] = {study.s: UNKNOWN}
    report = pure.recover(*study.args)
    assert report["completed"] == report["changed_blocked"] == 6
    row = policy.apply(study.original, report)["continuous"]["accounts"][0]
    assert row["completed_closes"] == 11 and "total" not in row


@pytest.mark.parametrize("bad", ["archive", "panel", "rights", "price", "status"])
def test_end_checks_reject_mid_replay_drift(study, monkeypatch, bad):
    def change(*_):
        if bad == "archive":
            study.original["plan"] = "changed"
        elif bad == "panel":
            menu = study.menus[study.days[0]]
            menu.close = replace(menu.close, inputs_sha256=digest("other"))
        elif bad == "rights":
            monkeypatch.setattr(policy.issuer, "load_rights", lambda: {})
        elif bad == "price":
            monkeypatch.setattr(first.distribution, "load_distribution", lambda: replace(
                study.p, price=study.p.price+D(1),
            ))
        else:
            def drift():
                raise ValueError("changed history")
            study.h.verify = drift

    with pytest.raises(ValueError):
        pure.recover(*study.args, progress=change)
    assert len(study.carried) == 3
