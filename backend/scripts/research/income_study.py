"""Replay the frozen income study. The receipt contains only new paths and diagnostics."""

import gzip
import json
import re
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from decimal import Context, localcontext
from hashlib import sha256
from pathlib import Path
from types import ModuleType

from scripts.research import (
    income_breadth as breadth,
    income_contributions as contributions,
    income_decisions as decisions,
    income_filings as filings,
    income_holdings as holdings,
    income_industry as industry,
    income_relative as relative,
    income_selection as selection,
    income_sequence as sequence,
    income_sizing as sizing,
    income_structure as structure,
    income_turnover as turnover,
    income_value_decisions as value_decisions,
    lake_market,
    lake_replay_audit as audit,
)
from scripts.research.income_concentration import Concentration
from scripts.research.income_industry_risk import IndustryRisk
from scripts.research.replay_pure_rights import _panel

SOURCE = (
    "20261229-0703-lake-source.json.gz",
    "3ca273f55eabfd2be0f4624b682abbb75dc10b0f7ab1ab06c73fb2320d4161b4",
    "bdcd4ff4a010baf626cc7604172fed14160741f7e5dfe385c813343f91196af6",
)
SNAPSHOT = 131
OLD, BASE, HOLD = audit.CONTROL
CALENDAR = ("start", "end", "sessions", "calendar_sha256")
encoded = audit.base.encoded
digest = audit.base.archives._canonical


@dataclass(frozen=True, slots=True)
class Design:
    version: str
    label: str
    plan: str
    plan_sha: str
    arms: tuple[str, ...]
    limit: int
    signals: ModuleType | None = None

    @property
    def names(self):
        return (*audit.CONTROL, *self.arms)

    @property
    def settings(self):
        return tuple(audit.study.settings(self.names))


BREADTH = Design(
    "income_breadth_v1",
    "income-breadth",
    "20261229-1610-income-breadth-plan",
    "662a02aeb300e1163dc482c9396114df2fdf67ab19d28d291e4733d8e352aa27",
    (*breadth.BUDGETS, selection.NAME, holdings.NAME),
    16_000_000,
)
INDUSTRY = Design(
    "income_industry_v1",
    "income-industry",
    "20261229-1653-income-industry-plan",
    "4133c1812b8ed0b159b36707a61b05f33b1adf51627d58e335377cbcb846cc39",
    (industry.UNIQUE, industry.PRIORITY),
    8_000_000,
)
MULTIFACTOR = Design(
    "income_multifactor_v1",
    "income-multifactor",
    "20261229-1732-income-multifactor-plan",
    "798809aa6e69deac6e2f897299e641eedd40603eb6b2043523aa9feaa16bcc99",
    decisions.ARMS,
    24_000_000,
    decisions,
)
VALUATION = Design(
    "income_valuation_v1",
    "income-valuation",
    "20261229-1827-income-valuation-plan",
    "66dcc03f4ded73479e5341d4d7db43903f28bbdd0df6cd6db658b3f9fe4b81e8",
    value_decisions.ARMS,
    24_000_000,
    value_decisions,
)
SEQUENCE = Design(
    "income_sequence_v1",
    "income-sequence",
    "20261229-1854-income-sequence-plan",
    "c9c9f435eab96224b0091e380b7aa4314886e430b0cb0a1b20ad1a8c78c723f2",
    sequence.ARMS,
    24_000_000,
    sequence,
)
FILINGS = Design(
    "income_filings_v1",
    "income-filings",
    "20261229-1912-income-filings-plan",
    "db7d84339ed610f7db71720a6a8bf14b3016ecd0d4fc35802aa91477da3274db",
    filings.ARMS,
    24_000_000,
    filings,
)
RELATIVE = Design(
    "income_relative_v1",
    "income-relative",
    "20261229-1928-income-relative-plan",
    "b2169050326b561e4063789f8ca782cf2091bc6a583f7313f0a88ee950d045a4",
    relative.ARMS,
    24_000_000,
    relative,
)
SIZING = Design(
    "income_sizing_v1",
    "income-sizing",
    "20261229-1937-income-sizing-plan",
    "c57db54d75f3b52ddb624bfcbf3f2a87a003a48fe75ea2410462292ccd4ed71b",
    sizing.ARMS,
    24_000_000,
    sizing,
)
STRUCTURE = Design(
    "income_structure_v1",
    "income-structure",
    "20261229-1955-income-structure-plan",
    "c52444403ab03ff2c51621070a38ab6fe3681c4084a4ef7a37e7304944999a45",
    structure.ARMS,
    24_000_000,
    structure,
)
GROWTH = Design(
    "income_growth_v1",
    "income-growth",
    "20261229-2008-income-growth-plan",
    "b3108e90ac3aa6fd013a70bcf22e6f265ac548a2da81ca286f5f6d0958ed9db0",
    filings.growth.ARMS,
    24_000_000,
    filings,
)
ROTATING = (
    decisions.risk.NAME,
    *value_decisions.impact.ARMS,
    *sequence.opportunity.ARMS,
    *filings.exits.ARMS,
    *sizing.ARMS,
    *structure.rules.EXIT,
    *filings.growth.ARMS,
)
BREADTH_REFERENCE = (
    "20261229-1646",
    "7229c300c8b75bb40ea92d4150b8ce412215c77428fdc682455365b34152e53a",
)


def registered():
    return (
        BREADTH,
        INDUSTRY,
        MULTIFACTOR,
        VALUATION,
        SEQUENCE,
        FILINGS,
        RELATIVE,
        SIZING,
        STRUCTURE,
        GROWTH,
    )


def _require_registered(design):
    if not any(design is d for d in registered()):
        raise ValueError("unknown income study")


def contract(design=BREADTH):
    """Seal the research scope and policy, independently of platform line endings."""
    _require_registered(design)
    plan = Path(__file__).resolve().parents[3] / "aiDoc" / "research" / f"{design.plan}.md"
    if sha256(plan.read_text(encoding="utf8").encode()).hexdigest() != design.plan_sha:
        raise ValueError("changed income preregistration")
    default = audit.study.orders.DEFAULT_BUDGET
    result = dict(
        version=design.version,
        plan=design.plan,
        plan_sha256=design.plan_sha,
        research_only=True,
        automatic_promotion=False,
        ex_post=True,
        pit_verified=False,
        tradability_verified=False,
        survivorship_bias_resolved=False,
        snapshot=SNAPSHOT,
        source_sha256=SOURCE[1],
        panel_sha256=audit.base.PANEL,
        names=list(design.names),
        budgets=encoded({n: asdict(breadth.BUDGETS.get(n, default)) for n in design.names}),
    )
    if design is not BREADTH:
        result["control_notes_sha256"] = BREADTH_REFERENCE[1]
    return result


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

    def __init__(self, setup, market, *, trace=False, observations, design=BREADTH):
        if setup.name not in design.names:
            raise ValueError("unregistered income book")
        super().__init__(setup, market, trace=trace)
        if setup.name in breadth.BUDGETS:
            self.active = breadth.policy(setup.name)
        elif setup.name == selection.NAME:
            self.active = selection.Selection()
        elif setup.name == holdings.NAME:
            self.active = holdings.Refill()
        elif setup.name in INDUSTRY.arms:
            self.active = industry.policy(setup.name)
        elif design.signals and setup.name in design.arms:
            self.active = design.signals.policy(setup.name)
            if setup.name in ROTATING:
                self.stocks = turnover.Ledger(supplemental=setup.supplemental)
        self.observations = observations
        self.risk = Concentration()
        self.sectors = IndustryRisk() if design is INDUSTRY else None

    def decision(self, market, candidates, equity):
        if self.setup.name == decisions.panel.SCHEDULED:
            return decisions.scheduled(self, market, candidates[self.setup.name], equity)
        return super().decision(market, candidates, equity)

    def _mark(self, market):
        equity = super()._mark(market)
        if self.active and len(self.holdings) > self.active.budget.seats:
            raise ValueError("too many stocks after opening")
        self.risk.observe(self, market)
        if self.sectors:
            self.sectors.observe(self, market)
        return equity

    def outcome(self, expected):
        row = super().outcome(expected)
        group = self.observations[str(expected[0]), str(expected[-1])]
        if self.setup in group:
            raise ValueError("repeated income account")
        extra = None
        if "blocked" not in row:
            extra = dict(risk=self.risk.finish(self), **_orders(self, row))
            if self.sectors:
                extra["industry"] = self.sectors.finish(self)
            if self.setup.name in ROTATING:
                extra["stocks"] = turnover.by_symbol(
                    self, row, allow_partial=self.setup.name in SIZING.arms
                )
            elif self.active:
                extra["stocks"] = contributions.by_symbol(self, row)
        group[self.setup] = extra
        return row


class Books:
    tariffs = Book.tariffs

    def __init__(self, design=BREADTH):
        self.design = design
        self.observations = defaultdict(dict)

    def __call__(self, setup, market, *, trace):
        return Book(setup, market, trace=trace, observations=self.observations, design=self.design)


def _check_group(section, paths, baseline, previous, design=BREADTH):
    size = len(previous)
    if (
        any(section[k] != baseline[k] for k in CALENDAR)
        or section["accounts"][:size] != baseline["accounts"]
        or paths[:size] != previous
    ):
        raise ValueError("candidate batch changed original controls")
    # Daily policies have one economic path. The nominal review clock changes only counts.
    daily = {}
    for cfg, row, path in zip(design.settings, section["accounts"], paths, strict=True):
        if (
            any(row[k] != v for k, v in asdict(cfg).items())
            or path[0] != row.get("completed_closes", section["sessions"])
            or not re.fullmatch("[0-9a-f]{64}", path[1])
        ):
            raise ValueError("misaligned income path")
        if cfg.name in (OLD, BASE, decisions.panel.SCHEDULED):
            continue
        key = cfg.name, cfg.offset, cfg.supplemental, cfg.stress
        economic = {k: v for k, v in row.items() if k not in ("interval", "audit")}
        clock = {"decisions"}
        if cfg.name in ROTATING:
            clock.add("off_cycle_exits")
        economic["audit"] = {k: v for k, v in row.get("audit", {}).items() if k not in clock}
        if key in daily and daily[key] != (path, economic):
            raise ValueError("daily portfolio changed with the review clock")
        daily[key] = path, economic


def control_notes(design):
    """Reuse the original three controls after the first study."""
    if design is BREADTH:
        return [None] * 7
    prior = read(*BREADTH_REFERENCE)
    if prior["contract"] != contract(BREADTH):
        raise ValueError("wrong source of control observations")
    return prior["periods"]


def _notes(notes, group, previous, size, design=INDUSTRY):
    if previous is None:
        return notes
    if previous["calendar_sha256"] != group["calendar_sha256"]:
        raise ValueError("control observations use a different calendar")
    if design.signals:
        if notes[:size] != previous["notes"][:size]:
            raise ValueError("replay changed control observations")
        return notes[size:]
    # Only store the industry measurements for already archived controls.
    for i, (current, prior) in enumerate(zip(notes[:size], previous["notes"][:size], strict=True)):
        if current is not None:
            notes[i] = current.pop("industry")
        if current != prior:
            raise ValueError("industry replay changed control observations")
    return notes


def restore_notes(group, previous, size, design=INDUSTRY):
    notes = group["notes"]
    if previous is None:
        return notes
    if previous["calendar_sha256"] != group["calendar_sha256"]:
        raise ValueError("different calendar for archived control observations")
    if design.signals:
        return previous["notes"][:size] + notes
    merged = []
    for sectors, prior in zip(notes[:size], previous["notes"][:size], strict=True):
        if (sectors is None) != (prior is None):
            raise ValueError("inconsistent interruption of an industry control")
        merged.append(None if prior is None else dict(prior, industry=sectors))
    return merged + notes[size:]


def _receipt(reference, trial, observations, design):
    original, current = reference["result"], trial["result"]
    ignore = {"names", "continuous", "windows", "batches"}
    if (
        trial["proof"] != reference["proof"]
        or tuple(current["names"]) != design.names
        or any(current[k] != v for k, v in original.items() if k not in ignore)
    ):
        raise ValueError("different market, costs or verified source")
    audit.base.costs._batches(original, current)
    groups = []
    for section, paths, before, previous, prior in zip(
        periods(current),
        trial["paths"],
        periods(original),
        reference["paths"],
        control_notes(design),
        strict=True,
    ):
        _check_group(section, paths, before, previous, design)
        data = observations[section["start"], section["end"]]
        settings = design.settings
        if data.keys() != set(settings):
            raise ValueError("incomplete income observations")
        size = len(previous)
        notes = encoded([data[key] for key in settings])
        groups.append(
            dict(
                calendar_sha256=section["calendar_sha256"],
                accounts=section["accounts"][size:],
                paths=paths[size:],
                notes=_notes(notes, section, prior, size, design),
            )
        )
    return dict(
        contract=contract(design), batches=current["batches"], proof=trial["proof"], periods=groups
    )


def replay(prepared, controls, design=BREADTH, *, signals=None):
    """Only run candidates after the full standalone control batch matches the source."""
    if lake_market._active.get() != SNAPSHOT:
        raise ValueError("requires the pinned DuckLake snapshot")
    contract(design)
    reference = source()
    closes = audit.check(reference, controls)
    print("reconciled control closes", closes, flush=True)
    history, menus, *_ = prepared
    days = history.days[-audit.study.venue.SAMPLE :]
    if audit.base.digest(_panel(days, history, menus)) != audit.base.PANEL:
        raise ValueError("income inputs changed after control replay")
    if design.signals:
        if design.signals is filings and signals is None:
            raise ValueError("prepare annual inputs outside the research snapshot")
        if signals is None:
            joint, proof = design.signals.prepare(history, menus)
        else:
            joint, proof = design.signals.combine(menus, *signals)
        design.signals.validate_proof(proof)
        prepared = history, joint, *prepared[2:]
    elif signals is not None:
        raise ValueError("unexpected additional factors")
    books = Books(design)
    trial = audit.run(design.names, books, prepared=prepared)
    print("candidate execution seconds", trial["seconds"]["execution"], flush=True)
    result = _receipt(reference, trial, books.observations, design)
    if design.signals:
        design.signals.verify(joint, proof)
        result["signals"] = proof
    return result


def run(design=BREADTH):
    with localcontext(Context(prec=28)):
        with lake_market.snapshot() as snapshot:
            if snapshot != SNAPSHOT:
                raise ValueError("wrong research generation")
            prepared = audit.inputs()
            controls = audit.run(prepared=prepared)
            if design.signals is not filings:
                return replay(prepared, controls, design)
        # Annual originals require their own control connection, outside the reader.
        signals = filings.inputs(prepared[1])
        with lake_market.snapshot():
            return replay(prepared, controls, design, signals=signals)


def receipt_path(stamp, design=BREADTH):
    _require_registered(design)
    if not re.fullmatch(r"[0-9]{8}-[0-9]{4}", stamp):
        raise ValueError("expected a local minute stamp")
    return audit.FOLDER / f"{stamp}-lake-{design.label}.json.gz"


def read(stamp, packed_sha256, design=BREADTH):
    target = receipt_path(stamp, design)
    if target.stat().st_size > design.limit:
        raise ValueError("oversize income receipt")
    packed = target.read_bytes()
    if sha256(packed).hexdigest() != packed_sha256:
        raise ValueError("income receipt digest mismatch")
    receipt = json.loads(gzip.decompress(packed))
    if receipt["contract"] != contract(design):
        raise ValueError("income receipt belongs to a different study")
    return receipt


def store(stamp, receipt, design=BREADTH):
    """No overwrite and no second copy on an identical replay."""
    path = receipt_path(stamp, design)
    if receipt["contract"] != contract(design):
        raise ValueError("wrong income contract for storage")
    if not path.exists():
        blob = json.dumps(
            receipt, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")
        ).encode()
        packed = gzip.compress(blob, compresslevel=5, mtime=0)
        if len(packed) > design.limit:
            raise ValueError(f"{design.label} receipt too large")
        with path.open("xb") as handle:
            handle.write(packed)
    checksum = sha256(path.read_bytes()).hexdigest()
    if digest(read(stamp, checksum, design)) != digest(receipt):
        raise ValueError("different research receipt at this timestamp")
    return checksum
