"""Read-only paired pure-stock experiment. Opt in to two bounded local research archives."""

import argparse
import gzip
import json
import re
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType

from scripts.research import (
    compare_mixed_costs as costs,
    compare_pure_stock as report,
    mixed_cash_orders as orders,
    pure_stock_positions as positions,
    pure_stock_selection as selection,
    pure_stock_signals as signals,
    replay_mixed_accounts as study,
    replay_mixed_breadth_rights as archives,
    replay_mixed_policy_rights as rights,
    replay_mixed_sources as sources,
)

NAMES = (*positions.NAMES, *signals.POLICIES)
CONTROL = ("old", "inc_stocks")
PANEL = "33e77721b5c4a599a189076f2bd9e40b25237f48c04c9052d104511f86e1c76a"
PERSONAL = (
    "20261228-1623-three-portfolio-rules-huaxin.json.gz",
    "a9c73ed6226747b1031e80ee8d852002e184db5021ca350f5006bc1fb0a9a3b8",
    "2230b4addc2f73c6c49eb74de0984d309f4d4841f8ed74ed418affc45860d482",
)
digest = study.venue.replay.digest
encoded = rights._encoded


@dataclass(frozen=True, slots=True)
class Menu:
    day: date
    old: tuple
    close: selection.Close
    previous: frozenset | None

    def values(self):
        # Verification and acquisition only. Each book uses just the current day.
        return (self.old, *self.close.values())


def prepare(h, *, progress=None):
    closes, panel = selection.build(h, progress=progress)
    days = h.days[-study.venue.SAMPLE:]
    menus = {}
    for i, day in enumerate(days):
        old = study.ranks._stocks(*h.tape[day])["old"]
        previous = (
            frozenset(p.symbol for p in closes[days[i-20]]["income"]) if i >= 20 else None
        )
        menus[day] = Menu(day, old, closes[day], previous)
    result = encoded(panel)
    if digest(result) != PANEL:
        raise ValueError("changed shortlist, holding watch or eligible market")
    return MappingProxyType(menus), result


def queues(rows, ids, panel, extra):
    return dict.fromkeys(NAMES, extra)


def _controls(rows, ids, panel, extra):
    return dict.fromkeys(CONTROL, extra)


class Book(study.ledger.Book):
    tariffs = orders.HUAXIN

    def __init__(self, setup, market, *, trace=False):
        super().__init__(setup, market, trace=trace)
        self.active = signals.Signals(setup.name) if setup.name in signals.POLICIES else None

    def decision(self, market, candidates, equity):
        menu = candidates[self.setup.name]
        if self.active is not None:
            return self.active.decide(self, market, menu, equity)
        return positions.decision(self, market, menu, equity)

    def _schedule(self, market, decision, equity, blocked, retry, cash, *, occupied=frozenset()):
        if self.active is None:
            return super()._schedule(
                market, decision, equity, blocked, retry, cash, occupied=occupied,
            )
        if self.plan is not None or self.pending or occupied:
            raise ValueError("active strategy cannot inherit stale orders")
        if decision is None:
            if self.active.live:
                raise ValueError("lost an outstanding sale")
            return
        self.pending = orders.freeze(
            market, decision, self.holdings, self.prices, equity, cash, self.setup.stress,
            self.audit, tariffs=self.tariffs, budget=self.active.budget,
        )
        self.active.frozen(self, market)

    def _after_open(self, market, blocked, retry, buys, sells, first):
        if self.active is not None:
            self.active.opened(self, market, buys, sells, first)

    def rights_prefix(self):
        if self.active is not None:
            return dict(
                live=sorted(self.active.live), events=self.active.events,
                entries=self.active.entries,
            )
        return None

    def outcome(self, expected):
        row = super().outcome(expected)
        if "blocked" not in row and self.tariffs == orders.HUAXIN:
            row.update(
                execution_sha256=costs.execution_sha256(self.fills),
                holdings_sha256=costs.holdings_sha256(self.holdings),
            )
            if self.active is not None:
                row["journal"] = self.active.finish(self)
        return row


class Legacy(Book):
    tariffs = orders.TARIFFS


def verify_paths(result, reference, names):
    """Compare every original field including order logs, marks, cash, taxes and stops."""
    proof = {}
    for name in names:
        one = []
        for seq, (current, prior) in enumerate(zip(
            [result["continuous"], *result["windows"]],
            [reference["continuous"], *reference["windows"]], strict=True,
        )):
            a = sources._arm(current, name)
            b = sources._arm(prior, name)
            if len(a) != 160 or a != b:
                for i, (x, y) in enumerate(zip(a, b, strict=True)):
                    if x != y:
                        diff = sorted(k for k in x.keys() | y.keys() if x.get(k) != y.get(k))
                        raise ValueError(f"control mismatch {name} window {seq} row {i} {diff}")
                raise ValueError("missing control accounts")
            one.append(digest(a))
        if len(one) != 7:
            raise ValueError("incomplete control periods")
        proof[name] = digest(one)
    return proof


def check_legacy(h, menus, *, progress=None):
    result = encoded(study.replay(
        h, names=CONTROL, queues=_controls, proof=dict(tariff="legacy"), progress=progress,
        book_class=Legacy, extra_stocks=menus,
    ))
    return verify_paths(result, archives.source(), CONTROL)


def rules(panel, controls):
    if panel.get("watch_version") != selection.WATCH_VERSION:
        raise ValueError("expected disclosure and cash-cut checks outside buy eligibility")
    return dict(
        plan=report.PLAN, controls_plan="20261228-1632-pure-stock-controls",
        tariff="huaxin", primary="floor", baseline=report.BASE, interval=60,
        signal_plan=signals.PLAN, signal_primary="exit_thesis", signals=signals.VERSION,
        reinvestment_plan=signals.REINVESTMENT,
        positions=positions.VERSION, exits=signals.contract(),
        panel=panel, panel_sha256=digest(panel),
        legacy_body=archives.BODY, legacy_checks=controls, personal_body=PERSONAL[2],
    )


def personal(h, menus, proof, *, progress=None):
    from scripts.research.replay_pure_rights import _panel

    if (
        digest(_panel(h.days[-study.venue.SAMPLE:], h, menus)) != PANEL
        or proof["panel_sha256"] != PANEL or digest(proof["panel"]) != PANEL
        or digest(proof) != digest(rules(proof["panel"], proof["legacy_checks"]))
    ):
        raise ValueError("unverified personal-rate experiment inputs")
    data = study.replay(
        h, names=NAMES, queues=queues, proof=proof, progress=progress,
        book_class=Book, extra_stocks=menus,
    )
    data.update(version=report.SOURCE, plan=report.PLAN, automatic_promotion=False)
    result = encoded(data)
    proof = verify_paths(result, archives._open(*PERSONAL), ("old",))
    result["personal_checks"] = proof
    return result


def _progress(label):
    def write(*items):
        print(label, *items, flush=True)
    return write


def _store(prefix, suffix, record, cap):
    if not re.fullmatch(r"[0-9]{8}-[0-9]{4}", prefix) or suffix not in (
        "stock", "rights", "disclosures", "disclosure-rights", "bank", "bank-rights", "peers",
        "exit-counterfactual", "entry-counterfactual", "annual-increment",
        "transition", "transition-rights",
        "entry", "entry-rights", "entry-jinke",
        "peer-switch-scope", "peer-switch", "peer-switch-rights",
        "peer-switch-staggered",
    ):
        raise ValueError("expected a local minute stamp and approved research product")
    target = Path("data/backtests") / f"{prefix}-pure-{suffix}.json.gz"
    blob = json.dumps(
        record, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode()
    packed = gzip.compress(blob, compresslevel=6, mtime=0)
    if len(packed) > cap:
        raise ValueError("bounded research archive exceeded")
    if target.exists():
        if target.read_bytes() != packed:
            raise ValueError("refusing to overwrite a different experiment")
    else:
        with target.open("xb") as handle:
            handle.write(packed)
    received = target.read_bytes()
    if packed != received or gzip.decompress(received) != blob:
        raise ValueError("archive readback failure")
    print(target, len(received), sha256(packed).hexdigest(), sha256(blob).hexdigest(), flush=True)


def run(*, store=None):
    from scripts.research import pure_stock_journal as journal, replay_pure_rights as scenario

    h = study.venue.history(study.load_market())
    print("market", digest(h.proof), flush=True)
    menus, panel = prepare(h, progress=_progress("panel"))
    print("panel", digest(panel), flush=True)
    checks = check_legacy(h, menus, progress=_progress("legacy"))
    print("legacy", checks, flush=True)
    original = personal(h, menus, rules(panel, checks), progress=_progress("personal"))
    report.summarize(original)
    print("journal", digest(journal.audit(original, menus)), flush=True)
    print("personal", original["personal_checks"], flush=True)
    if store:
        _store(store, "stock", original, 20_000_000)
    sidecar = encoded(scenario.recover(
        original, h, menus, Book, queues, progress=_progress("rights"),
    ))
    derived = rights.apply(original, sidecar)
    report.summarize(derived)
    print("derived journal", digest(journal.audit(derived, menus)), flush=True)
    if store:
        _store(store, "rights", sidecar, 5_000_000)
    print("non-subscription", sidecar["affected"], sidecar["completed"], flush=True)
    return original, sidecar


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--store", help="yyyyMMdd-HHmm, two bounded local archives")
    run(store=cli.parse_args().store)
