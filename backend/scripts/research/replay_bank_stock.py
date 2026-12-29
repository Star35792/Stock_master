"""Separate ex-post bank study with the frozen B panel and personal-rate account book."""

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from scripts.research import bank_stock_policy as policy, replay_pure_stock as base

SOURCE, PLAN = policy.VERSION, policy.PLAN
CONTROL = ("old", "inc_stocks", "exit_daily")
NAMES = (*CONTROL, *policy.NAMES)
study, digest, encoded = base.study, base.digest, base.encoded


@dataclass(frozen=True, slots=True)
class Menu(base.Menu):
    reports: Mapping[str, policy.Observation]


def bank_evidence(lists):
    return dict(
        sessions=len(lists), nonempty_days=sum(bool(a) for _, a, _ in lists),
        changed_days=sum(a != b for _, a, b in lists),
        candidate_places=sum(len(a) for _, a, _ in lists),
        substituted_places=sum(len(set(a)-set(b)) for _, a, b in lists),
        lists_sha256=digest(lists),
    )


def evidence(menus):
    """Tie every visible bank observation and both matched lists to the original close."""
    days = list(menus)
    if not days or days != sorted(set(days)):
        raise ValueError("invalid bank calendar")
    tracked, latest, documents = set(), {}, {}
    hashes, controls, counts, labels = [], [], Counter(), Counter()
    for day, menu in menus.items():
        if not isinstance(menu, Menu) or menu.day != day:
            raise ValueError("misaligned bank menu")
        queue = menu.close["income"]
        tracked.update(p.symbol for p in queue if p.industry in policy.BANKS)
        if (
            not isinstance(menu.reports, MappingProxyType)
            or not menu.reports.keys() <= tracked <= menu.close.trends.keys()
        ):
            raise ValueError("untracked bank disclosure")
        today = []
        for symbol in sorted(menu.reports):
            item = policy.visible(menu, symbol)
            if item is None:
                raise ValueError("stale, absent or not yet public bank report")
            key = symbol, item.year, item.day
            if symbol in latest and key < latest[symbol]:
                raise ValueError("reverted bank report")
            latest[symbol] = key
            if key not in documents:
                documents[key] = item, digest(item.evidence())
            prior, fingerprint = documents[key]
            if item is not prior and fingerprint != digest(item.evidence()):
                raise ValueError("ambiguous bank report version")
            today.append((symbol, fingerprint))
        hashes.append((day, digest(today)))
        counts["observations"] += len(today)
        for pick in queue:
            if pick.industry not in policy.BANKS:
                continue
            labels[pick.industry] += 1
            item = menu.reports.get(pick.symbol)
            if item is not None:
                counts["reported"] += 1
                counts["complete"] += item.level >= 1
                counts["profit"] += item.level >= 2
        controls.append((day, *policy.bank_lists(menu)))
    return dict(
        version=SOURCE, sessions=len(days), calendar=digest(days),
        observations=counts["observations"], symbols=len(latest), documents=len(documents),
        bank_candidates=labels.total(), bank_by_label=dict(sorted(labels.items())),
        bank_reported=counts["reported"], bank_complete=counts["complete"],
        bank_profit=counts["profit"], bank_control=bank_evidence(controls),
        observations_sha256=digest(hashes),
        documents_sha256=digest([(k, documents[k][1]) for k in sorted(documents)]),
        research_only=True, ex_post=True, pit_verified=False, automatic_promotion=False,
    )


def prepare(menus, reports):
    if not isinstance(reports, Mapping) or reports.keys() != menus.keys():
        raise ValueError("different bank projection calendar")
    enriched = {}
    for day, menu in menus.items():
        if not isinstance(reports[day], Mapping):
            raise ValueError("missing bank report mapping")
        enriched[day] = Menu(
            menu.day, menu.old, menu.close, menu.previous, MappingProxyType(dict(reports[day])),
        )
    enriched = MappingProxyType(enriched)
    return enriched, evidence(enriched)


def rules(base_rules, proof, filing_provenance):
    counts = proof["bank_control"]
    if (
        not isinstance(filing_provenance, Mapping)
        or filing_provenance.get("research_only") is not True
        or filing_provenance.get("ex_post") is not True
        or filing_provenance.get("pit_verified") is not False
        or filing_provenance.get("automatic_promotion") is not False
        or any(not base.costs.SHA.fullmatch(filing_provenance.get(k) or "") for k in (
            "scope_sha256", "receipts_sha256", "values_sha256",
        ))
        or base_rules != encoded(base.rules(base_rules["panel"], base_rules["legacy_checks"]))
        or proof["version"] != SOURCE or proof["calendar"] != base_rules["panel"]["calendar"]
        or proof["sessions"] != base_rules["panel"]["sessions"]
        or proof["research_only"] is not True or proof["ex_post"] is not True
        or proof["pit_verified"] is not False or proof["automatic_promotion"] is not False
        or not proof["bank_by_label"].keys() <= policy.BANKS
        or sum(proof["bank_by_label"].values()) != proof["bank_candidates"]
        or counts["sessions"] != proof["sessions"]
        or not base.costs.SHA.fullmatch(counts["lists_sha256"])
        or not 0 <= counts["changed_days"] <= counts["nonempty_days"] <= proof["sessions"]
        or not counts["changed_days"] <= counts["substituted_places"] <= counts["candidate_places"]
        or not counts["nonempty_days"] <= counts["candidate_places"] <= proof["bank_profit"]
        or not proof["bank_profit"] <= proof["bank_complete"] <= proof["bank_reported"]
        or proof["bank_reported"] > proof["bank_candidates"]
    ):
        raise ValueError("different bank coverage, personal-rate panel or research settings")
    result, filings = encoded(base_rules), encoded(dict(filing_provenance))
    result.update(
        plan=PLAN, primary=policy.PRIMARY, signal_primary=policy.PRIMARY,
        exits={"exit_daily": result["exits"]["exit_daily"], **policy.contract()},
        base_plan=base_rules["plan"], base_rules_sha256=digest(base_rules),
        disclosures=encoded(proof), disclosures_sha256=digest(proof),
        filing_provenance=filings, filing_sha256=digest(filings),
    )
    return result


def queues(rows, ids, panel, extra):
    return dict.fromkeys(NAMES, extra)


class Book(base.Book):
    def __init__(self, setup, market, *, trace=False):
        if setup.name not in NAMES:
            raise ValueError("unknown bank account")
        super().__init__(setup, market, trace=trace)
        if setup.name in policy.NAMES:
            self.active = policy.Policy(setup.name)

    def rights_prefix(self):
        if isinstance(self.active, policy.Policy):
            return self.active.prefix()
        return super().rights_prefix()


def _validate(h, menus, config, original):
    from scripts.research.replay_pure_rights import _panel

    base.report._contract(original)
    if (
        tuple(original["names"]) != base.NAMES or "non_subscription" in original
        or digest(h.proof) != digest(original["data"])
        or digest(_panel(h.days[-study.venue.SAMPLE:], h, menus))
        != original["rules"]["panel_sha256"]
    ):
        raise ValueError("different bank control archive, panel or market")
    proof = evidence(menus)
    expected = rules(original["rules"], proof, config["filing_provenance"])
    if not proof["bank_complete"] or digest(expected) != digest(config):
        raise ValueError("unmatched or unmeasurable bank disclosure panel")
    return expected


def personal(h, enriched, rules, base_original, *, progress=None):
    """The caller authenticates the sealed first-round archive before invoking the replay."""
    config = _validate(h, enriched, rules, base_original)
    body = base.archives._canonical(base_original)
    raw = study.replay(
        h, names=NAMES, queues=queues, proof=config, progress=progress,
        book_class=Book, extra_stocks=enriched,
    )
    raw.update(version=SOURCE, plan=PLAN, automatic_promotion=False)
    result = encoded(raw)
    del raw
    for k in (
        "data", "issuer", "capital", "costs", "fill_version", "book_version",
        "metrics", "pairs_version", "intervals", "offsets",
    ):
        if result[k] != base_original[k]:
            raise ValueError("changed bank comparison inputs")
    for window, source in zip(
        [result["continuous"], *result["windows"]],
        [base_original["continuous"], *base_original["windows"]], strict=True,
    ):
        if any(window[k] != source[k] for k in ("start", "end", "sessions", "calendar_sha256")):
            raise ValueError("changed bank comparison calendar")
    result["personal_checks"] = base.verify_paths(result, base_original, CONTROL)
    result["base_original_sha256"] = body
    return result
