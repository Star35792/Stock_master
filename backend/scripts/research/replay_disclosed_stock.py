"""Replay original annual reports against the frozen personal-rate pure-stock cohort.

The caller authenticates the base archive and supplies projected, version-resolved
reports. This experiment is an ex-post reconstruction, never a receipt-time feed.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from types import MappingProxyType

from scripts.ingest import cninfo_annual_market as notices
from scripts.research import (
    disclosed_stock_policy as d,
    replay_pure_stock as base,
)

SOURCE, PLAN = d.VERSION, d.PLAN
CONTROL = ("old", "inc_stocks", "exit_daily", "exit_value_hold")
NAMES = (*CONTROL, *d.NAMES)
study, digest, encoded = base.study, base.digest, base.encoded


@dataclass(frozen=True, slots=True)
class Menu(base.Menu):
    # Leave values() unchanged. Reports never add a symbol to a market request or queue.
    reports: Mapping[str, d.Observation]


def industry_evidence(lists):
    """Count security-day substitutions once, independent of account starts and costs."""
    return dict(
        plan=d.INDUSTRY_PLAN, sessions=len(lists),
        nonempty_days=sum(bool(a) for _, a, _ in lists),
        changed_days=sum(a != b for _, a, b in lists),
        candidate_places=sum(len(a) for _, a, _ in lists),
        substituted_places=sum(len(set(a)-set(b)) for _, a, b in lists),
        lists_sha256=digest(lists),
    )


def evidence(menus):
    """Hash every date, including empty closes, and every version's exact measures once."""
    days = list(menus)
    if not days or any(type(day) is not date for day in days) or days != sorted(set(days)):
        raise ValueError("invalid disclosure calendar")
    latest, documents, hashes, matched = {}, {}, [], []
    observed = current = comparable = 0
    available = {"income": 0, "value": 0}
    for day, menu in menus.items():
        if (
            not isinstance(menu, Menu) or menu.day != day
            or not isinstance(menu.reports, MappingProxyType)
            or not menu.reports.keys() <= menu.close.trends.keys()
        ):
            raise ValueError("misaligned disclosure menu or untracked company")
        today = []
        for symbol in sorted(menu.reports):
            item = d._visible(menu.reports, symbol, day)
            if item is None:
                raise ValueError("missing, stale or not yet public annual report")
            key = symbol, item.year, item.day
            if symbol in latest and key < latest[symbol]:
                raise ValueError("reverted annual report")
            latest[symbol] = key
            if key not in documents:
                documents[key] = item, digest(item.evidence())
            original, receipt = documents[key]
            if item is not original and receipt != digest(item.evidence()):
                raise ValueError("conflicting versions of one annual report")
            today.append((symbol, receipt))
            current += item.level >= 1
            comparable += len(item.prior) == 2 and all(
                None not in pair.values() for pair in item.prior.values()
            )
        observed += len(today)
        hashes.append((day, digest(today)))
        matched.append((day, *d.peer_lists(menu)))
        for queue in available:
            available[queue] += sum(
                pick.industry in d.ORDINARY and pick.symbol in menu.reports
                and menu.reports[pick.symbol].level >= 1
                for pick in menu.close[queue]
            )
    return dict(
        version=SOURCE, sessions=len(days), calendar=digest(days),
        observations=observed, symbols=len(latest), documents=len(documents),
        current_complete=current, prior_complete=comparable, ordinary_complete=available,
        observations_sha256=digest(hashes), industry_control=industry_evidence(matched),
        documents_sha256=digest([(k, documents[k][1]) for k in sorted(documents)]),
        research_only=True, ex_post=True, pit_verified=False, automatic_promotion=False,
    )


def prepare(menus, reports):
    """Freeze daily membership while sharing original menus' closes and immutable reports."""
    if not isinstance(reports, Mapping) or reports.keys() != menus.keys():
        raise ValueError("missing or unexpected disclosure close")
    enriched = {}
    for day, menu in menus.items():
        if not isinstance(reports[day], Mapping):
            raise ValueError("expected a per-symbol annual report projection")
        enriched[day] = Menu(
            menu.day, menu.old, menu.close, menu.previous, MappingProxyType(dict(reports[day])),
        )
    frozen = MappingProxyType(enriched)
    return frozen, evidence(frozen)


def rules(base_rules, proof, filing_provenance):
    """Bind the fixed choices and provenance without embedding daily reports in the archive."""
    match = proof.get("industry_control", {})
    if (
        not isinstance(filing_provenance, Mapping) or not filing_provenance
        or base_rules != encoded(base.rules(base_rules["panel"], base_rules["legacy_checks"]))
        or proof["version"] != SOURCE
        or proof["calendar"] != base_rules["panel"]["calendar"]
        or proof["sessions"] != base_rules["panel"]["sessions"]
        or match.get("plan") != d.INDUSTRY_PLAN or match.get("sessions") != proof["sessions"]
        or not base.costs.SHA.fullmatch(match.get("lists_sha256", ""))
        or any(type(match.get(k)) is not int for k in (
            "sessions", "nonempty_days", "changed_days", "candidate_places", "substituted_places",
        ))
        or not 0 <= match["changed_days"] <= match["nonempty_days"] <= proof["sessions"]
        or not match["changed_days"] <= match["substituted_places"] <= match["candidate_places"]
        or match["candidate_places"] < match["nonempty_days"]
        or match["candidate_places"] > proof["ordinary_complete"]["value"]
        or match["candidate_places"] > match["nonempty_days"] * base.orders.rank.KEEP
        or match["substituted_places"] > match["changed_days"] * base.orders.rank.KEEP
        or proof["research_only"] is not True or proof["ex_post"] is not True
        or proof["pit_verified"] is not False or proof["automatic_promotion"] is not False
    ):
        raise ValueError("different personal-rate panel, rules or disclosure provenance")
    filings = encoded(dict(filing_provenance))
    result = encoded(base_rules)
    exits = {k: result["exits"][k] for k in CONTROL[2:]}
    result.update(
        plan=PLAN, industry_plan=d.INDUSTRY_PLAN, primary=d.PRIMARY,
        signal_primary=d.PRIMARY, exits=exits | d.contract(),
        base_plan=base_rules["plan"], base_rules_sha256=digest(base_rules),
        disclosures=encoded(proof), disclosures_sha256=digest(proof),
        filing_provenance=filings, filing_sha256=digest(filings),
    )
    return result


def queues(rows, ids, panel, extra):
    return dict.fromkeys(NAMES, extra)


class Book(base.Book):
    """Reuse the exact auction, pending-order, rights and tax mechanics of the controls."""

    def __init__(self, setup, market, *, trace=False):
        if setup.name not in NAMES:
            raise ValueError("unknown disclosure account")
        super().__init__(setup, market, trace=trace)
        if setup.name in d.NAMES:
            self.active = d.Policy(setup.name)

    def rights_prefix(self):
        if isinstance(self.active, d.Policy):
            return self.active.prefix()
        return super().rights_prefix()


def _validate(h, menus, config, original):
    # Reuse the identical tests of old ranks, lagged membership and the entire close panel.
    from scripts.research.replay_pure_rights import _panel

    base.report._contract(original)
    days = h.days[-study.venue.SAMPLE:]
    if (
        tuple(original["names"]) != base.NAMES or "non_subscription" in original
        or digest(h.proof) != digest(original["data"])
        or digest(_panel(days, h, menus)) != original["rules"]["panel_sha256"]
    ):
        raise ValueError("different personal-rate archive, market or candidate panel")
    proof = evidence(menus)
    expected = rules(original["rules"], proof, config["filing_provenance"])
    if digest(expected) != digest(config) or not notices.valid_screen(config["filing_provenance"]):
        raise ValueError("unmatched disclosure rules or observations")
    if not proof["ordinary_complete"]["value"]:
        raise ValueError("no usable ordinary-company reports for the primary comparison")
    return expected


def _verify(result, original):
    for key in (
        "data", "issuer", "capital", "costs", "fill_version", "book_version",
        "metrics", "pairs_version", "intervals", "offsets",
    ):
        if result[key] != original[key]:
            raise ValueError(f"changed comparison input {key}")
    for current, reference in zip(
        [result["continuous"], *result["windows"]],
        [original["continuous"], *original["windows"]], strict=True,
    ):
        if any(
            current[k] != reference[k] for k in ("start", "end", "sessions", "calendar_sha256")
        ):
            raise ValueError("changed comparison calendar")
    return base.verify_paths(result, original, CONTROL)


def personal(h, enriched, rules, base_original, *, progress=None):
    """Run all 19 arms, requiring full equality for every original control account."""
    config = _validate(h, enriched, rules, base_original)
    body = base.archives._canonical(base_original)
    raw = study.replay(
        h, names=NAMES, queues=queues, proof=config, progress=progress,
        book_class=Book, extra_stocks=enriched,
    )
    raw.update(version=SOURCE, plan=PLAN, automatic_promotion=False)
    result = encoded(raw)
    del raw
    result["personal_checks"] = _verify(result, base_original)
    result["base_original_sha256"] = body
    return result
