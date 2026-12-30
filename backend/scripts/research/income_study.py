"""Replay the frozen income study. The receipt contains only new paths and diagnostics."""

import gzip
import json
import re
from collections import Counter, defaultdict
from dataclasses import asdict
from decimal import Context, localcontext
from hashlib import sha256
from pathlib import Path

from scripts.research import (
    income_breadth as breadth,
    income_contributions as contributions,
    income_holdings as holdings,
    income_selection as selection,
    lake_market,
    lake_replay_audit as audit,
)
from scripts.research.income_concentration import Concentration
from scripts.research.replay_pure_rights import _panel

PLAN = "20261229-1610-income-breadth-plan"
PLAN_SHA = "662a02aeb300e1163dc482c9396114df2fdf67ab19d28d291e4733d8e352aa27"
SOURCE = (
    "20261229-0703-lake-source.json.gz",
    "3ca273f55eabfd2be0f4624b682abbb75dc10b0f7ab1ab06c73fb2320d4161b4",
    "bdcd4ff4a010baf626cc7604172fed14160741f7e5dfe385c813343f91196af6",
)
SNAPSHOT = 131
VERSION = "income_breadth_v1"
LABEL = "income-breadth"
OLD, BASE, HOLD = audit.CONTROL
ARMS = (*breadth.BUDGETS, selection.NAME, holdings.NAME)
NAMES = (*audit.CONTROL, *ARMS)
SETTINGS = tuple(audit.study.settings(NAMES))
CALENDAR = ("start", "end", "sessions", "calendar_sha256")
encoded = audit.base.encoded
digest = audit.base.archives._canonical


def contract():
    """Seal the research scope and policy, independently of platform line endings."""
    plan = Path(__file__).resolve().parents[3] / "aiDoc" / "research" / f"{PLAN}.md"
    if sha256(plan.read_text(encoding="utf8").encode()).hexdigest() != PLAN_SHA:
        raise ValueError("changed income preregistration")
    default = audit.study.orders.DEFAULT_BUDGET
    return dict(
        version=VERSION,
        plan=PLAN,
        plan_sha256=PLAN_SHA,
        research_only=True,
        automatic_promotion=False,
        ex_post=True,
        pit_verified=False,
        tradability_verified=False,
        survivorship_bias_resolved=False,
        snapshot=SNAPSHOT,
        source_sha256=SOURCE[1],
        panel_sha256=audit.base.PANEL,
        names=list(NAMES),
        budgets=encoded({n: asdict(breadth.BUDGETS.get(n, default)) for n in NAMES}),
    )


def source():
    return audit.base.archives._open(*SOURCE)


def periods(result):
    return [result["continuous"], *result["windows"]]


def _orders(book, row):
    """Retain rejection and outstanding details absent from the filled-entry journal."""
    filled = {(f[1], f[2]) for f in book.fills}
    rejected = [r for r in book.log if (r[1], r[2]) not in filled]
    reasons = Counter(r[-1] for r in rejected)
    recorded = {k[7:]: v for k, v in row["audit"].items() if k.startswith("reject_") and v}
    if (
        len(filled) != row["trades"]
        or reasons != recorded
        or len(filled) + len(rejected) + row["pending"] != row["audit"].get("orders", 0)
    ):
        raise ValueError("order journal does not reconcile")
    return dict(rejected=rejected, pending=[asdict(o) for o in book.pending])


class Book(audit.AuditedBook):
    """Collect post-mark observations separately so the control rows remain comparable."""

    def __init__(self, setup, market, *, trace=False, observations):
        super().__init__(setup, market, trace=trace)
        if setup.name in breadth.BUDGETS:
            self.active = breadth.policy(setup.name)
        elif setup.name == selection.NAME:
            self.active = selection.Selection()
        elif setup.name == holdings.NAME:
            self.active = holdings.Refill()
        elif setup.name not in audit.CONTROL:
            raise ValueError("unregistered income book")
        self.observations = observations
        self.risk = Concentration()

    def _mark(self, market):
        equity = super()._mark(market)
        if self.active and len(self.holdings) > self.active.budget.seats:
            raise ValueError("too many stocks after opening")
        self.risk.observe(self, market)
        return equity

    def outcome(self, expected):
        row = super().outcome(expected)
        group = self.observations[str(expected[0]), str(expected[-1])]
        if self.setup in group:
            raise ValueError("repeated income account")
        extra = None
        if "blocked" not in row:
            extra = dict(risk=self.risk.finish(self), **_orders(self, row))
            if self.active:
                extra["stocks"] = contributions.by_symbol(self, row)
        group[self.setup] = extra
        return row


class Books:
    tariffs = Book.tariffs

    def __init__(self):
        self.observations = defaultdict(dict)

    def __call__(self, setup, market, *, trace):
        return Book(setup, market, trace=trace, observations=self.observations)


def _check_group(section, paths, baseline, previous):
    size = len(previous)
    if (
        any(section[k] != baseline[k] for k in CALENDAR)
        or section["accounts"][:size] != baseline["accounts"]
        or paths[:size] != previous
    ):
        raise ValueError("candidate batch changed original controls")
    # Daily policies have one economic path. The nominal review clock changes only counts.
    daily = {}
    for cfg, row, path in zip(SETTINGS, section["accounts"], paths, strict=True):
        if (
            any(row[k] != v for k, v in asdict(cfg).items())
            or path[0] != row.get("completed_closes", section["sessions"])
            or not re.fullmatch("[0-9a-f]{64}", path[1])
        ):
            raise ValueError("misaligned income path")
        if cfg.name in (OLD, BASE):
            continue
        key = cfg.name, cfg.offset, cfg.supplemental, cfg.stress
        economic = {k: v for k, v in row.items() if k not in ("interval", "audit")}
        economic["audit"] = {k: v for k, v in row.get("audit", {}).items() if k != "decisions"}
        if key in daily and daily[key] != (path, economic):
            raise ValueError("daily portfolio changed with the review clock")
        daily[key] = path, economic


def _receipt(reference, trial, observations):
    original, current = reference["result"], trial["result"]
    ignore = {"names", "continuous", "windows", "batches"}
    if (
        trial["proof"] != reference["proof"]
        or tuple(current["names"]) != NAMES
        or any(current[k] != v for k, v in original.items() if k not in ignore)
    ):
        raise ValueError("different market, costs or verified source")
    audit.base.costs._batches(original, current)
    groups = []
    for section, paths, before, previous in zip(
        periods(current), trial["paths"], periods(original), reference["paths"], strict=True
    ):
        _check_group(section, paths, before, previous)
        data = observations[section["start"], section["end"]]
        if data.keys() != set(SETTINGS):
            raise ValueError("incomplete income observations")
        size = len(previous)
        groups.append(
            dict(
                calendar_sha256=section["calendar_sha256"],
                accounts=section["accounts"][size:],
                paths=paths[size:],
                notes=encoded([data[key] for key in SETTINGS]),
            )
        )
    return dict(
        contract=contract(), batches=current["batches"], proof=trial["proof"], periods=groups
    )


def replay(prepared, controls):
    """Only run candidates after the full standalone control batch matches the source."""
    if lake_market._active.get() != SNAPSHOT:
        raise ValueError("requires the pinned DuckLake snapshot")
    contract()
    reference = source()
    closes = audit.check(reference, controls)
    print("reconciled control closes", closes, flush=True)
    history, menus, *_ = prepared
    days = history.days[-audit.study.venue.SAMPLE :]
    if audit.base.digest(_panel(days, history, menus)) != audit.base.PANEL:
        raise ValueError("income inputs changed after control replay")
    books = Books()
    trial = audit.run(NAMES, books, prepared=prepared)
    print("candidate execution seconds", trial["seconds"]["execution"], flush=True)
    return _receipt(reference, trial, books.observations)


def run():
    with localcontext(Context(prec=28)), lake_market.snapshot() as snapshot:
        if snapshot != SNAPSHOT:
            raise ValueError("wrong research generation")
        prepared = audit.inputs()
        return replay(prepared, audit.run(prepared=prepared))


def receipt_path(stamp):
    if not re.fullmatch(r"[0-9]{8}-[0-9]{4}", stamp):
        raise ValueError("expected a local minute stamp")
    return audit.FOLDER / f"{stamp}-lake-{LABEL}.json.gz"


def read(stamp, packed_sha256):
    target = receipt_path(stamp)
    if target.stat().st_size > 16_000_000:
        raise ValueError("oversize income receipt")
    packed = target.read_bytes()
    if sha256(packed).hexdigest() != packed_sha256:
        raise ValueError("income receipt digest mismatch")
    return json.loads(gzip.decompress(packed))


def store(stamp, receipt):
    """No overwrite and no second copy on an identical replay."""
    path = receipt_path(stamp)
    if not path.exists():
        audit.archive(stamp, LABEL, receipt)
    checksum = sha256(path.read_bytes()).hexdigest()
    if digest(read(stamp, checksum)) != digest(receipt):
        raise ValueError("different research receipt at this timestamp")
    return checksum
