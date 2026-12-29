"""Three arrival-time policies, original B controls and identical source accounting."""

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from scripts.research import (
    pure_entry_counterfactual as timing,
    pure_entry_portfolio as policy,
    replay_bank_stock as banks,
    replay_disclosed_stock as annual,
    replay_pure_stock as base,
)

SOURCE, PLAN = policy.VERSION, policy.PLAN
CONTROL = ("old", "inc_stocks", "exit_hold", "exit_daily")
NAMES = (*CONTROL, *policy.NAMES)
study, digest, encoded = base.study, base.digest, base.encoded
# Explicit whitelist. The single-seat observation end and future trigger upper
# bound can never enter an account's daily inputs.
KNOWN = (
    "index", "symbol", "signal", "year", "fiscal_year", "route", "industry", "rank",
    "batch_id", "sha256", "published", "yield_floor", "median", "evidence_sha256",
)


@dataclass(frozen=True, slots=True)
class Arrival:
    details: Mapping
    first: base.selection.Watch


@dataclass(frozen=True, slots=True)
class Menu(base.Menu):
    index: int
    ordinary: annual.Menu
    bank: banks.Menu
    ranks: Mapping
    arrivals: tuple[Arrival, ...]


def _ranks(ordinary, bank):
    return MappingProxyType({
        route: MappingProxyType(timing._queue(route, menu))
        for route, menu in (("ordinary", ordinary), ("bank", bank))
    })


def _starts(menus, events):
    days, incoming = list(menus), defaultdict(list)
    for event in events:
        details = MappingProxyType({key: event[key] for key in KNOWN})
        i = event["index"]
        watch = menus[days[i]].close.watch[event["symbol"]]
        incoming[i].append(Arrival(details, watch))
    return incoming


def _menus(menus, ordinary, bank, events):
    incoming = _starts(menus, events)
    return MappingProxyType({
        d: Menu(
            d, m.old, m.close, m.previous, i, ordinary[d], bank[d],
            _ranks(ordinary[d], bank[d]), tuple(incoming[i]),
        ) for i, (d, m) in enumerate(menus.items())
    })


def evidence(menus):
    days = list(menus)
    ordinary = {d: m.ordinary for d, m in menus.items()}
    bank = {d: m.bank for d, m in menus.items()}
    plan = timing._schedule(days, dict(ordinary=ordinary, bank=bank))
    incoming = _starts(menus, plan["events"])
    admitted = []
    for i, (day, menu) in enumerate(menus.items()):
        if (
            not isinstance(menu, Menu) or menu.index != i or day != menu.day
            or menu.arrivals != tuple(incoming[i])
            or menu.ranks != _ranks(menu.ordinary, menu.bank)
            or any(
                (m.day, m.close, m.previous, m.old) != (day, menu.close, menu.previous, menu.old)
                for m in (menu.ordinary, menu.bank)
            )
        ):
            raise ValueError("different entry calendar, arrivals or quality rankings")
        admitted.append((day, {k: dict(v) for k, v in menu.ranks.items()}))
    known = [dict(event.details) for m in menus.values() for event in m.arrivals]
    return dict(
        annual.evidence(ordinary), bank=banks.evidence(bank),
        arrivals=dict(
            version=timing.VERSION, plan=timing.PLAN, wait=timing.WAIT, exclude=timing.HORIZON,
            count=len(known), counts=plan["counts"], tail=len(known)-plan["mature"]["count"],
            events_sha256=plan["events_sha256"], known_sha256=digest(known),
            rankings_sha256=digest(admitted),
        ),
    )


def rules(base_rules, proof, filing_provenance):
    ordinary = {k: v for k, v in filing_provenance.items() if k != "bank"}
    bank = filing_provenance["bank"]
    timing._source(ordinary, bank)
    a = {k: v for k, v in proof.items() if k not in ("bank", "arrivals")}
    parent = annual.rules(base_rules, a, ordinary)
    bparent = banks.rules(base_rules, proof["bank"], bank)
    events = proof["arrivals"]
    if (
        events["version"] != timing.VERSION or events["plan"] != timing.PLAN
        or events["wait"] != timing.WAIT or timing.WAIT != 20
        or events["exclude"] != timing.HORIZON or timing.HORIZON != 60
        or events["count"] != sum(v.get("selected", 0) for v in events["counts"].values())
        or not 0 <= events["tail"] <= events["count"]
        or any(not base.costs.SHA.fullmatch(events[k]) for k in (
            "known_sha256", "events_sha256", "rankings_sha256",
        ))
    ):
        raise ValueError("different frozen entry cohort")
    source, config = encoded(filing_provenance), encoded(base_rules)
    config.update(
        plan=PLAN, primary=policy.PRIMARY, signal_primary=policy.PRIMARY,
        exits={k: config["exits"][k] for k in CONTROL[2:]} | policy.contract(),
        base_plan=base_rules["plan"], base_rules_sha256=digest(base_rules),
        ordinary_rules_sha256=digest(parent), bank_rules_sha256=digest(bparent),
        disclosures=encoded(proof), disclosures_sha256=digest(proof),
        filing_provenance=source, filing_sha256=digest(source),
    )
    return config


def prepare(menus, enriched, benriched, cfg, bcfg):
    """Authenticate the two daily projections and the common first-arrival calendar."""
    source = dict(cfg["filing_provenance"], bank=bcfg["filing_provenance"])
    plan = timing.schedule(menus, enriched, benriched, cfg, bcfg)
    augmented = _menus(menus, enriched, benriched, plan["events"])
    proof = evidence(augmented)
    panel = base.selection.evidence(list(menus), {d: m.close for d, m in menus.items()})
    config = rules(encoded(base.rules(panel, cfg["legacy_checks"])), proof, source)
    if (
        config["ordinary_rules_sha256"] != digest(cfg)
        or config["bank_rules_sha256"] != digest(bcfg)
        or plan["events_sha256"] != proof["arrivals"]["events_sha256"]
    ):
        raise ValueError("changed original projections or first-entry schedule")
    return augmented, config


def queues(rows, ids, panel, extra):
    return dict.fromkeys(NAMES, extra)


class Book(base.Book):
    def __init__(self, setup, market, *, trace=False):
        if setup.name not in NAMES:
            raise ValueError("unknown entry account")
        super().__init__(setup, market, trace=trace)
        if setup.name in policy.NAMES:
            self.active = policy.Policy(setup.name)

    def required(self):
        watching = set()
        if self.failure is None and isinstance(self.active, policy.Policy):
            watching.update(self.active.waiting)
        return super().required() | watching

    def rights_prefix(self):
        if isinstance(self.active, policy.Policy):
            return self.active.prefix()
        return super().rights_prefix()


def _validate(h, menus, config, original):
    from scripts.research.replay_pure_rights import _panel

    base.report._contract(original)
    expected = rules(original["rules"], evidence(menus), config["filing_provenance"])
    if (
        tuple(original["names"]) != base.NAMES or "non_subscription" in original
        or digest(expected) != digest(config) or digest(h.proof) != digest(original["data"])
        or digest(_panel(h.days[-study.venue.SAMPLE:], h, menus)) != base.PANEL
        or expected["panel_sha256"] != base.PANEL
    ):
        raise ValueError("unmatched entry reference, sources or investment cohort")
    return expected


def personal(h, enriched, rules, base_original, *, progress=None):
    """Replay all accounts from inception, including unresolved end-of-window watches."""
    config = _validate(h, enriched, rules, base_original)
    body = base.archives._canonical(base_original)
    raw = study.replay(
        h, names=NAMES, queues=queues, proof=config, progress=progress,
        book_class=Book, extra_stocks=enriched,
    )
    raw.update(version=SOURCE, plan=PLAN, automatic_promotion=False)
    result = encoded(raw)
    del raw
    for key in (
        "data", "issuer", "capital", "costs", "fill_version", "book_version",
        "metrics", "pairs_version", "intervals", "offsets",
    ):
        if result[key] != base_original[key]:
            raise ValueError("different full-account entry inputs")
    for period, prior in zip(
        [result["continuous"], *result["windows"]],
        [base_original["continuous"], *base_original["windows"]], strict=True,
    ):
        if any(period[k] != prior[k] for k in ("start", "end", "sessions", "calendar_sha256")):
            raise ValueError("different entry comparison calendar")
    result["personal_checks"] = base.verify_paths(result, base_original, CONTROL)
    result["base_original_sha256"] = body
    return result
