"""Personal-rate full B transition replay, bound to the screened ordinary originals."""

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from types import MappingProxyType

from scripts.research import (
    disclosed_stock_market as projection,
    pure_transition_policy as policy,
    replay_disclosed_stock as annual,
    replay_pure_stock as base,
)

SOURCE, PLAN = policy.VERSION, policy.PLAN
CONTROL = ("old", "inc_stocks", "exit_hold", "exit_daily")
NAMES = (*CONTROL, *policy.NAMES)
study, digest, encoded = base.study, base.digest, base.encoded
notices = projection.notices


@dataclass(frozen=True, slots=True)
class Menu(annual.Menu):
    previous_day: date | None
    previous_income: frozenset[str]
    # Only withdrawals effective at this close, never a future invalidation date.
    invalidated: Mapping[str, date]


def _current(rows):
    return frozenset(p.symbol for p in rows.close["income"])


def _screen(source):
    if (
        not notices.valid_screen(source)
        or source["directory"]["selection"] != notices.SCREENED_DIRECTORY
        or source["version"] != projection.filings.VERSION
        or source["shortlist_scope_sha256"] != projection.SCOPE
        or source["timing"] != "close_after_announcement"
        or source["local_clock"]["strict"] is not True or source["local_clock"]["documents"]
        or source["reconstructed"]["strict"] is not False or source["issues"].get("uncollected")
        or any(source[k] is not v for k, v in (
            ("research_only", True), ("ex_post", True),
            ("automatic_promotion", False), ("pit_verified", False),
        ))
    ):
        raise ValueError("unauthenticated transition screen or local observation")


def _windows(enriched, market):
    out, last, previous = {}, None, None
    for day, menu in enriched.items():
        invalidated = {}
        if previous is not None:
            for s, item in menu.reports.items():
                prior = previous.reports.get(s)
                if prior is None or item.day < last:
                    continue
                stop = market.directory[s, prior.year].invalidated
                if stop is not None and stop < day:
                    invalidated[s] = stop
        out[day] = Menu(
            day, menu.old, menu.close, menu.previous, menu.reports, last,
            _current(previous) if previous is not None else frozenset(),
            MappingProxyType(invalidated),
        )
        last, previous = day, menu
    return MappingProxyType(out)


def _census(menus):
    counts, reasons, candidates, vetoes = Counter(), Counter(), [], []
    tracked, previous = set(), None
    for day, menu in menus.items():
        if (
            not isinstance(menu, Menu) or menu.day != day
            or not isinstance(menu.invalidated, MappingProxyType)
            or menu.previous_day != (previous.day if previous is not None else None)
            or menu.previous_income != (_current(previous) if previous is not None else frozenset())
        ):
            raise ValueError("misaligned transition calendar")
        for s, stamp in sorted(menu.invalidated.items()):
            if (
                previous is None or s not in previous.reports or s not in menu.reports
                or not previous.day <= stamp < day or menu.reports[s].day < previous.day
            ):
                raise ValueError("invalid withdrawal window")
            vetoes.append((day, s, stamp))
        for pick in menu.close["income"]:
            counts["b_places"] += 1
            if pick.industry not in policy.annual.ORDINARY:
                counts["other_industry"] += 1
                continue
            item = menu.reports.get(pick.symbol)
            adverse = policy.causes(item)
            counts["incomplete" if adverse is None else "negative" if adverse else "healthy"] += 1
        if previous is not None:
            for s, item in sorted(menu.reports.items()):
                if item.day < previous.day or s not in tracked:
                    continue
                prior = previous.reports.get(s)
                reason = policy.transition(menu, s, prior, item)
                reasons[reason] += 1
                if reason == "transition":
                    candidates.append(dict(
                        day=day, symbol=s, fiscal_year=item.year,
                        previous_batch=prior.batch_id, batch_id=item.batch_id,
                        causes=policy.causes(item), still_on_list=s in _current(menu),
                    ))
        tracked.update(_current(menu))
        previous = menu
    return dict(
        tracked_b=len(tracked), placements=dict(counts), new_reports=dict(reasons),
        potential_events=len(candidates), potential_symbols=len({e["symbol"] for e in candidates}),
        events=candidates, events_sha256=digest(candidates), holding_status_checked=False,
        withdrawals=len(vetoes), withdrawals_sha256=digest(vetoes),
    )


def evidence(menus):
    # Existing V and B membership counts authenticate the unchanged observation
    # source only. All trading decisions consume just the income queue.
    return dict(annual.evidence(menus), screen_transition=_census(menus))


def prepare(menus, market, enriched, cfg):
    """In-memory preflight. The event ceiling does not assume actual ownership."""
    provenance = cfg["filing_provenance"]
    _screen(provenance)
    if (
        list(enriched) != list(menus)
        or any(
            (v.day, v.close, v.previous, v.old) != (
                enriched[d].day, enriched[d].close, enriched[d].previous, enriched[d].old,
            ) for d, v in menus.items()
        )
        or digest({k: provenance[k] for k in market.proof}) != digest(encoded(market.proof))
    ):
        raise ValueError("different transition issuer proof or base menus")
    strict, local = projection.project(menus, market, strict=True)
    reports, reconstructed = projection.project(menus, market, strict=False)
    if (
        any(strict.values()) or digest(local) != digest(provenance["local_clock"])
        or digest(reconstructed) != digest(provenance["reconstructed"])
        or any(enriched[d].reports != rows for d, rows in reports.items())
    ):
        raise ValueError("different transition observation or clock")
    panel = base.selection.evidence(list(menus), {d: m.close for d, m in menus.items()})
    original = encoded(base.rules(panel, cfg["legacy_checks"]))
    augmented = _windows(enriched, market)
    proof = evidence(augmented)
    prior = {k: v for k, v in proof.items() if k != "screen_transition"}
    if digest(annual.rules(original, prior, provenance)) != digest(cfg):
        raise ValueError("different screened disclosure controls")
    return augmented, rules(original, proof, provenance)


def rules(base_rules, proof, filing_provenance):
    _screen(filing_provenance)
    original = {k: v for k, v in proof.items() if k != "screen_transition"}
    annual.rules(base_rules, original, filing_provenance)
    census = proof["screen_transition"]
    counts = census["placements"]
    if (
        digest(census["events"]) != census["events_sha256"]
        or census["potential_events"] != len(census["events"])
        or census["potential_events"] != census["new_reports"].get("transition", 0)
        or census["holding_status_checked"] is not False
        or not base.costs.SHA.fullmatch(census["withdrawals_sha256"])
        or counts.get("negative", 0)+counts.get("healthy", 0)
        != proof["ordinary_complete"]["income"]
        or counts.get("b_places", 0) != sum(counts.get(k, 0) for k in (
            "other_industry", "healthy", "negative", "incomplete",
        ))
    ):
        raise ValueError("inconsistent B coverage or transition sample")
    result, source = encoded(base_rules), encoded(filing_provenance)
    result.update(
        plan=PLAN, primary=policy.PRIMARY, signal_primary=policy.PRIMARY,
        exits={k: result["exits"][k] for k in CONTROL[2:]} | policy.contract(),
        base_plan=base_rules["plan"], base_rules_sha256=digest(base_rules),
        disclosures=encoded(proof), disclosures_sha256=digest(proof),
        filing_provenance=source, filing_sha256=digest(source),
    )
    return result


def queues(rows, ids, panel, extra):
    return dict.fromkeys(NAMES, extra)


class Book(base.Book):
    def __init__(self, setup, market, *, trace=False):
        if setup.name not in NAMES:
            raise ValueError("unknown transition account")
        super().__init__(setup, market, trace=trace)
        if setup.name in policy.NAMES:
            self.active = policy.Policy(setup.name)

    def rights_prefix(self):
        if isinstance(self.active, policy.Policy):
            return self.active.prefix()
        return super().rights_prefix()


def personal(h, enriched, rules, base_original, *, progress=None):
    """Require the authenticated original and all four unmodified control paths."""
    from scripts.research import replay_pure_rights as scenario

    base.report._contract(base_original)
    proof = evidence(enriched)
    config = _config(base_original, proof, rules)
    if (
        tuple(base_original["names"]) != base.NAMES or "non_subscription" in base_original
        or digest(h.proof) != digest(base_original["data"])
        or digest(scenario._panel(h.days[-study.venue.SAMPLE:], h, enriched)) != base.PANEL
        or config["panel_sha256"] != base.PANEL
    ):
        raise ValueError("unmatched original, transition stock panel or history")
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
            raise ValueError("different transition account inputs")
    for window, original in zip(
        [result["continuous"], *result["windows"]],
        [base_original["continuous"], *base_original["windows"]], strict=True,
    ):
        if any(window[k] != original[k] for k in ("start", "end", "sessions", "calendar_sha256")):
            raise ValueError("different transition comparison calendar")
    result["personal_checks"] = base.verify_paths(result, base_original, CONTROL)
    result["base_original_sha256"] = body
    return result


def _config(original, proof, config):
    expected = rules(original["rules"], proof, config["filing_provenance"])
    if digest(expected) != digest(config):
        raise ValueError("changed transition strategy or filing evidence")
    return expected
