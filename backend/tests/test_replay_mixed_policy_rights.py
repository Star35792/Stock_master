"""Replay the real order and settlement paths on a small synthetic daily market."""

from copy import deepcopy
from dataclasses import replace
from decimal import Decimal as D
from types import MappingProxyType

import pytest

from scripts.research import replay_mixed_policy_rights as policy
from tests.test_mixed_stock_actions import UNKNOWN
from tests.test_replay_mixed_declined_rights import (
    case as market_fixture,
    encoded,
    proofs as issuer_fixture,
)

case, proofs = market_fixture, issuer_fixture
first, replay, digest = policy.first, policy.replay, policy.digest
settings = first.settings
NAMES = ("old", "fee")
VERSION = "test_policies"


def close(day):
    p = policy.panel
    return p.Close(
        MappingProxyType(dict.fromkeys(p.stock.ARMS, ())),
        MappingProxyType(dict.fromkeys(p.equity.ARMS, ())),
        p.timing.Signal(day, 2, 1, 1, 2, 1, 1),
    )


def prepare(case, monkeypatch, tariff="huaxin"):
    monkeypatch.setattr(first.pairs, "INTERVALS", (20,))
    monkeypatch.setattr(first.pairs, "OFFSETS", (0, 3))
    monkeypatch.setattr(first, "settings", settings)
    calls = []

    class Policy(first.ledger.Book):
        tariffs = first.orders.HUAXIN if tariff == "huaxin" else first.orders.TARIFFS

        def decision(self, market, candidates, equity):
            cfg = self.setup
            if len(self.days)-1 != cfg.offset:
                return None
            return first.orders.targets(
                market, "old", candidates[cfg.name], self.holdings, equity, cfg.stress,
                self.audit, tariffs=self.tariffs,
            )

        def rights_prefix(self):
            calls.append(self.setup.name)
            return dict(review=len(self.days), fee=tariff)

        def outcome(self, expected):
            row = super().outcome(expected)
            if "blocked" not in row:
                row.update(
                    execution_sha256=digest(self.fills), holdings_sha256=digest(self.holdings),
                )
            return row

    closes = {day: close(day) for day in case.days}
    old = replay.venue.batches

    def batches(h, required, *, start, distribution, extra_stocks):
        assert extra_stocks is closes
        yield from old(h, required, start=start, distribution=distribution)

    monkeypatch.setattr(replay.venue, "batches", batches)
    basket = first.ranks.queues()["old"]

    def queues(rows, ranks, funds, extra):
        assert closes[extra.signal.day] is extra
        return dict.fromkeys(NAMES, basket)

    def span(days):
        accounts = [Policy(cfg, case.h.funds, trace=True) for cfg in settings(NAMES)]
        for day in days:
            m = next(b for b in case.batches if day in b.days).day(day)
            for obj in accounts:
                obj.step(m, queues([], {}, {}, closes[day]))
        return first.summarize(accounts, days, NAMES)

    proof = policy.panel.evidence(case.days, closes)
    rules = dict(plan="test", panel=proof, panel_sha256=digest(proof), tariff=tariff)
    case.h.proof["common_calendar"] = digest(case.days)
    case.original = encoded(dict(
        case.result, **policy.FLAGS, version=VERSION, plan=rules["plan"], rules=rules,
        names=NAMES, data=case.h.proof, intervals=first.pairs.INTERVALS,
        offsets=first.pairs.OFFSETS,
        costs=[m.contract() for m in Policy.tariffs], continuous=span(case.days),
        windows=[span(case.days[:10]), span(case.days[10:])],
    ))
    case.prefixes = calls
    case.closes = closes
    case.options = dict(
        book=Policy, queues=queues, expected_rules=rules, version=VERSION, names=NAMES,
        body=policy.archive._canonical(case.original),
    )


def recover(case):
    return policy.recover(case.original, case.h, case.closes, **case.options)


@pytest.mark.parametrize("tariff", ["legacy", "huaxin"])
def test_unique_matching_crosses_batches_without_copying_a_trace(case, monkeypatch, tariff):
    prepare(case, monkeypatch, tariff)
    source = deepcopy(case.original)
    report = recover(case)
    assert report["source_sha256"] == case.options["body"]
    assert report["counts"]["by_window"] == [4, 4, 0]
    assert report["counts"]["by_name"] == {"old": 4, "fee": 4}
    assert report["declines_by_symbol"] == {case.s: 8}
    assert report["affected"] == report["completed"] == report["verified_declines"] == 8
    assert report["changed_blocked"] == 0 and not report["blocked_reasons"]
    assert report["tariff"] == tariff and len(case.prefixes) == 16
    assert len(case.carried) == 3 and case.carried[1] == {case.s}
    assert report["batches_sha256"] != report["prior_batches_sha256"]
    assert report == encoded(report)
    monkeypatch.setattr(policy.issuer, "load_rights", lambda: pytest.fail("offline only"))
    result = policy.apply(case.original, report)
    assert case.original == source
    assert result["non_subscription"]["completed"] == 8 and not result["automatic_promotion"]
    strict = result["continuous"]["accounts"][0]
    assert "trace" not in strict and strict["declined"] == 1
    assert D(strict["fees"]["commission"]) == (1 if tariff == "huaxin" else 5)
    assert not result["continuous"]["blocks"] and source["continuous"]["blocks"]
    assert result["windows"][1] == source["windows"][1]
    assert result["continuous"]["accounts"][2] == source["continuous"]["accounts"][2]
    strict["fees"]["commission"] = "changed"
    assert report["rows"][0]["outcome"]["fees"]["commission"] != "changed"
    result["continuous"]["accounts"][2]["trace"]["daily"].clear()
    assert case.original == source


def test_unexplained_later_action_still_blocks_and_preserves_first_decline(case, monkeypatch):
    prepare(case, monkeypatch)
    case.data.events[case.days[11]] = {case.s: UNKNOWN}
    report = recover(case)
    assert report["completed"] == report["changed_blocked"] == 4
    assert report["verified_declines"] == 8
    result = policy.apply(case.original, encoded(report))
    row = result["continuous"]["accounts"][0]
    assert row["completed_closes"] == 11 and "blocked" in row and "total" not in row
    assert result["windows"][0]["accounts"][0]["declined"] == 1
    assert case.original["continuous"]["accounts"][0]["completed_closes"] == 8


def test_no_matching_first_interruptions_never_starts_a_market_batch(case, monkeypatch):
    prepare(case, monkeypatch)
    for w in [case.original["continuous"], *case.original["windows"]]:
        for row in w["accounts"]:
            if "blocked" in row:
                row["blocked"] = "unverified succession"
        summary = first.pairs.describe(w["accounts"], names=NAMES)
        w.update({k: encoded(summary[k]) for k in ("groups", "blocks", "pairs")})
    case.options["body"] = policy.archive._canonical(case.original)
    report = recover(case)
    assert report["affected"] == report["completed"] == 0
    assert report["rows"] == report["batches"] == case.carried == []
    result = policy.apply(case.original, report)
    assert result["continuous"] == case.original["continuous"]
    assert result["windows"] == case.original["windows"]


@pytest.mark.parametrize("bad", [
    "tariff", "book", "prefix", "costs", "start", "calendar", "grid", "signal", "order",
    "panel", "ages", "supplement", "raw", "incomplete", "summary", "capital", "rules", "fund",
    "stale_group",
])
def test_mismatched_archive_or_policy_stops_before_market_replay(case, monkeypatch, bad):
    prepare(case, monkeypatch)
    original = case.original
    rows = original["continuous"]["accounts"]
    if bad == "tariff":
        original["rules"]["tariff"] = "legacy"
    elif bad == "book":
        case.options["book"].tariffs = first.orders.TARIFFS
    elif bad == "prefix":
        case.options["book"].rights_prefix = None
    elif bad == "costs":
        original["costs"][0]["stock"]["minimum"] = "5"
    elif bad == "start":
        original["windows"][0]["start"] = str(case.days[1])
    elif bad == "calendar":
        original["continuous"]["calendar_sha256"] = "changed"
    elif bad == "grid":
        rows[0] = deepcopy(rows[1])
    elif bad == "signal":
        rows[0]["first_signal"] = str(case.days[1])
    elif bad == "order":
        rows[0], rows[1] = rows[1], rows[0]
    elif bad == "panel":
        c = case.closes[case.days[0]]
        case.closes[case.days[0]] = replace(c, signal=replace(c.signal, up20=2))
    elif bad == "ages":
        rows[0]["completed_closes"] -= 1
    elif bad == "supplement":
        rows[2] = dict(rows[0], supplemental=True)
    elif bad == "raw":
        case.options["body"] = "0"*64
    elif bad == "incomplete":
        rows.pop()
    elif bad == "summary":
        rows[2]["fund_pnl"] = "8"
    elif bad == "stale_group":
        original["continuous"]["groups"][0]["blocked"] += 1
    elif bad == "capital":
        original["capital"] = "50001"
    elif bad == "rules":
        original["rules"]["plan"] = "changed"
    else:
        case.h.funds.sha256 = "changed"
    if bad != "raw":
        case.options["body"] = policy.archive._canonical(original)
    with pytest.raises(ValueError):
        recover(case)
    assert not case.carried


@pytest.mark.parametrize("bad", [
    "duplicate", "first", "prefix", "negative", "price", "cash", "added", "age", "fees",
    "tariff", "blocked", "receipt", "symbol", "holding", "execution", "clock", "stale",
    "annual", "total", "count", "timing", "original", "rule",
])
def test_ordinary_digest_replacement_cannot_hide_changed_terms_or_pnl(case, monkeypatch, bad):
    prepare(case, monkeypatch)
    report = recover(case)
    link = report["rows"][0]
    note = link["verified_declines"][0]
    new = link["outcome"]
    if bad == "duplicate":
        report["rows"][1] = deepcopy(link)
    elif bad == "first":
        new["first_signal"] = str(case.days[1])
    elif bad == "prefix":
        link["prefix_sha256"] = "missing"
    elif bad == "negative":
        note["held"] = -1
    elif bad == "price":
        note["price"] = "0"
    elif bad == "cash":
        note["cash_effect"] = "1"
    elif bad == "added":
        note["added"] = 1
    elif bad == "age":
        link["ages"][0] += 1
    elif bad == "fees":
        new["fees"]["commission"] = "3"
    elif bad == "tariff":
        report["tariff"] = "legacy"
    elif bad == "blocked":
        new.update(blocked="succession", completed_closes=11)
    elif bad == "receipt":
        report["rights"][0]["receipts"][0]["batch_id"] += 1
    elif bad == "symbol":
        note["symbol"] = "600000.SH"
    elif bad == "holding":
        new["holdings_sha256"] = "different"
    elif bad == "execution":
        new["execution_sha256"] = "different"
    elif bad == "clock":
        report["calendar"][0] = str(case.days[1])
    elif bad == "stale":
        report["batches"][0]["stock_universe"] = "stale"
        report["batches_sha256"] = digest(report["batches"])
    elif bad == "annual":
        new["years"][0]["total"] = "0"
    elif bad == "total":
        new["stock_pnl"] = "0"
    elif bad == "count":
        report["verified_declines"] += 1
    elif bad == "timing":
        link["original"]["offset"] = 3
    elif bad == "original":
        case.original["version"] = "different"
    else:
        report["version"] = "different"
    report["rows_sha256"] = digest(report["rows"])
    before = deepcopy(case.original)
    with pytest.raises(ValueError):
        policy.apply(case.original, report)
    assert case.original == before


def test_strict_and_declined_paths_must_also_match_hidden_policy_state(case, monkeypatch):
    prepare(case, monkeypatch)
    case.options["book"].rights_prefix = lambda b: dict(
        timing_state=int(isinstance(b.stocks, replay.rights.Ledger)),
    )
    with pytest.raises(ValueError, match="diverged before"):
        recover(case)


def test_end_verification_fails_if_three_issue_evidence_changes(case, monkeypatch):
    prepare(case, monkeypatch)
    prior = replay.issuer.load_rights()
    receipts = iter([prior, {}])
    monkeypatch.setattr(replay.issuer, "load_rights", lambda: next(receipts))
    with pytest.raises(ValueError, match="all three"):
        recover(case)
