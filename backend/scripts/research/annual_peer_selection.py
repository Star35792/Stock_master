"""One-seat, same-date, same-industry, same-fiscal-year selection diagnostic.

No portfolio recommendations, automatic exits, or archive writes. The caller
supplies the same authenticated projections as the two annual-report studies.
"""

from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import date
from decimal import Context, Decimal as D, localcontext
from statistics import median
from types import SimpleNamespace

from scripts.research import (
    replay_bank_stock as banks,
    replay_disclosed_stock as annual,
    replay_pure_rights as rights,
    replay_pure_stock as base,
)

PLAN = "20261228-1905-stock-annual-peer-selection"
VERSION = "annual_peer_selection_v1"
HORIZON = 60
SEAT = D(6250)
CAPITAL = D(50000)
SIDES = ("quality", "peer")
ROUTES = {
    "ordinary": ("value", "exit_value_hold", annual.d.peer_lists),
    "bank": ("income", "exit_daily", banks.policy.bank_lists),
}
SCENARIOS = {
    ("supplemental" if extra else "strict") + ("_stress" if stress else "_base"): (extra, stress)
    for extra, stress in base.report.SCENARIOS
}
FLAGS = dict(
    research_only=True, ex_post=True, pit_verified=False, automatic_promotion=False,
    tradability_verified=False, survivorship_bias_resolved=False,
)
_REASONS = ("already_used", "no_same_year_peer", "peer_already_used", "unequal_remaining")
_DAILY = (
    "places", "overlap", "different", "paired", "tail",
    *(side+"_"+why for side in SIDES for why in _REASONS),
)
study, digest, encoded = base.study, base.digest, base.encoded


def _verify(menus, enriched, benriched, cfg, bcfg):
    days = list(menus)
    if (
        len(days) != 1440 or days[0] != date(2021, 1, 18) or days[-1] != date(2026, 12, 25)
        or days != sorted(set(days)) or list(enriched) != days or list(benriched) != days
    ):
        raise ValueError("unmatched annual comparison calendar")
    panel = encoded(base.selection.evidence(days, {d: m.close for d, m in menus.items()}))
    if digest(panel) != base.PANEL:
        raise ValueError("different pure-stock close panel")
    original = encoded(base.rules(panel, cfg["legacy_checks"]))
    sources = {}
    for route, module, enhanced, rules in (
        ("ordinary", annual, enriched, cfg), ("bank", banks, benriched, bcfg),
    ):
        if any(
            value.day != day or enhanced[day].close != value.close
            or enhanced[day].old != value.old or enhanced[day].previous != value.previous
            for day, value in menus.items()
        ):
            raise ValueError("not the same underlying menus")
        provenance = rules["filing_provenance"]
        if route == "ordinary" and not annual.notices.valid_screen(provenance):
            raise ValueError("missing ordinary version screen")
        proof = module.evidence(enhanced)
        if (
            digest(module.rules(original, proof, provenance)) != digest(rules)
            or any(provenance.get(k) is not FLAGS[k] for k in (
                "research_only", "ex_post", "pit_verified", "automatic_promotion",
            ))
            or any(not base.costs.SHA.fullmatch(provenance[k]) for k in (
                "scope_sha256", "values_sha256", "receipts_sha256",
            ))
        ):
            raise ValueError("unverified annual peer metadata")
        sources[route] = dict(
            plan=module.PLAN, rules_sha256=digest(rules), observations_sha256=digest(proof),
            filing_sha256=digest(provenance), documents=proof["documents"],
        )
    return dict(panel_sha256=base.PANEL, calendar_sha256=digest(days), **sources)


def _candidate(menu, rank, pick):
    report = menu.reports[pick.symbol]
    return dict(
        symbol=pick.symbol, rank=rank, batch_id=report.batch_id, sha256=report.sha256,
        published=report.day, lag_days=(menu.day-report.day).days, level=report.level,
        evidence_sha256=digest(report.evidence()),
    )


def _match(route, menu, seen, i, days):
    queue, _, select = ROUTES[route]
    ranks = {p.symbol: (n, p) for n, p in enumerate(menu.close[queue], 1)}
    quality, peer = select(menu)
    if (
        len(quality) != len(peer) or len(set(quality)) != len(quality)
        or len(set(peer)) != len(peer)
    ):
        raise ValueError("unequal or duplicate peer pools")
    overlap = set(quality).intersection(peer)
    totals = Counter(
        sessions=1, places=len(quality), overlap=len(overlap), nonempty_days=int(bool(quality)),
        different=len(quality)-len(overlap), changed_days=int(quality != peer),
    )
    labels = banks.policy.BANKS if route == "bank" else annual.d.ORDINARY
    for s, (_, pick) in ranks.items():
        if pick.industry not in labels:
            continue
        totals["in_scope"] += 1
        item = menu.reports.get(s)
        if item is None:
            totals["missing_report"] += 1
        elif item.level < 3:
            totals[("incomplete", "profit_rejected", "profit_only")[item.level]] += 1
    if totals["in_scope"] != len(quality)+sum(
        totals[k] for k in ("missing_report", "incomplete", "profit_rejected", "profit_only")
    ):
        raise ValueError("unreconciled annual quality gates")
    groups = defaultdict(lambda: [[], []])
    for side, names in enumerate((quality, peer)):
        for s in names:
            if s in overlap:
                continue
            item, pick = menu.reports[s], ranks[s][1]
            if item.day >= menu.day or item.symbol != s or (
                item.level < 3 if side == 0 else item.level != 2
            ):
                raise ValueError("not an incremental quality distinction")
            groups[pick.industry, item.year][side].append(s)
    events = []
    for (industry, year), pools in groups.items():
        fresh = [[s for s in pool if (s, year) not in seen] for pool in pools]
        n = min(map(len, fresh))
        for k, side in enumerate(SIDES):
            totals[side+"_already_used"] += len(pools[k])-len(fresh[k])
            why = "unequal_remaining"
            if not pools[1-k]:
                why = "no_same_year_peer"
            elif not fresh[1-k]:
                why = "peer_already_used"
            totals[side+"_"+why] += len(fresh[k])-n
        for a, b in zip(fresh[0][:n], fresh[1][:n], strict=True):
            seen.update(((a, year), (b, year)))
            end = days[i+HORIZON] if i+HORIZON < len(days) else None
            events.append(dict(
                index=i, signal=menu.day, year=menu.day.year, fiscal_year=year, route=route,
                industry=industry, queue=queue, through=end, tail=end is None,
                quality=_candidate(menu, *ranks[a]), peer=_candidate(menu, *ranks[b]),
            ))
            totals["tail"] += end is None
    totals["paired"] = len(events)
    if any(
        totals["paired"]+sum(totals[s+"_"+r] for r in _REASONS) != totals["different"]
        for s in SIDES
    ):
        raise ValueError("unreconciled annual peer exclusions")
    return events, totals


def _schedule(days, enriched, benriched):
    seen, events, daily = set(), [], []
    yearly = defaultdict(lambda: defaultdict(Counter))
    totals = defaultdict(Counter)
    for i, day in enumerate(days):
        entry = [day]
        for route, menu in (("ordinary", enriched[day]), ("bank", benriched[day])):
            matches, counts = _match(route, menu, seen, i, days)
            events.extend(matches)
            totals[route].update(counts)
            yearly[str(day.year)][route].update(counts)
            entry.append([counts[k] for k in _DAILY])
        daily.append(entry)
    if len(seen) != 2*len(events):
        raise ValueError("reused company-year evidence")
    return dict(
        totals=dict(totals), annual={y: dict(v) for y, v in yearly.items()},
        daily_columns=_DAILY, daily_routes=tuple(ROUTES), daily=daily,
        daily_sha256=digest(daily), events=events, events_sha256=digest(events),
    )


def schedule(menus, enriched, benriched, cfg, bcfg):
    """Verify and freeze the exact disagreement sample without requesting market batches."""
    sources = _verify(menus, enriched, benriched, cfg, bcfg)
    report = _schedule(list(menus), enriched, benriched)
    for route, rules, key in (
        ("ordinary", cfg, "industry_control"), ("bank", bcfg, "bank_control"),
    ):
        recorded = rules["disclosures"][key]
        counts = report["totals"][route]
        if (
            any(counts[k] != recorded[k] for k in ("sessions", "nonempty_days", "changed_days"))
            or counts["different"] != recorded["substituted_places"]
            or counts["places"] != recorded["candidate_places"]
        ):
            raise ValueError("different peer candidate populations")
    return encoded(dict(
        version=VERSION, plan=PLAN, **FLAGS, sources=sources, horizon=HORIZON,
        **report,
    ))


def _start(event, menu, funds):
    queue, name, _ = ROUTES[event["route"]]
    legs = {}
    for side in SIDES:
        record = event[side]
        pick = menu.close[queue][record["rank"]-1]
        if (
            pick.symbol != record["symbol"] or pick.industry != event["industry"]
            or pick.source != queue or str(menu.day) != str(event["signal"])
        ):
            raise ValueError("different event rank, industry or signal")
        for key, flags in SCENARIOS.items():
            setup = study.ledger.Setup(name, HORIZON, 0, *flags)
            book = base.Book(setup, funds)
            if (
                book.active.sell != "hold" or not book.active.daily or book.active.queue != queue
                or book.cash != CAPITAL or book.tariffs != base.orders.HUAXIN
            ):
                raise ValueError("different holding or account policy")
            legs[key, side] = book, pick
    return legs


def _step(legs, market):
    # The existing daily-entry policy sees one name at t and no candidates later.
    # This keeps all four auctions, the account ledger and mark rules unchanged.
    for book, pick in legs.values():
        queue = () if book.days else (pick,)
        menu = SimpleNamespace(day=market.day, close={pick.source: queue})
        book.step(market, {book.setup.name: menu})


def _leg(book, pick, days):
    row = book.outcome(days)
    if len(book.log) > 1 or len(book.fills) > 1:
        raise ValueError("multiple orders for one comparison seat")
    receipt = dict(
        sent=bool(book.log or book.pending), filled=bool(book.fills),
        held_closes=book.audit["holding_days"], path_sha256=digest(book.equity),
        order_sha256=digest(book.log), fills_sha256=digest(book.fills),
    )
    if book.log:
        (signal, day, s, n, limit, reserve, reason), = book.log
        if (
            signal != days[0] or day != days[1] or s != pick.symbol
            or n <= 0 or n % base.orders.LOT or not 0 < reserve <= SEAT
        ):
            raise ValueError("unexpected peer order")
        receipt.update(day=day, quantity=n, limit=limit, reserve=reserve, outcome=reason)
    elif book.pending:
        receipt.update(outcome="interrupted_before_auction", pending=asdict(book.pending[0]))
    else:
        receipt.update(outcome="no_affordable_reserved_lot")
    if book.fills:
        fill, = book.fills
        if (
            not book.log or fill[:5] != book.log[0][:5] or fill[-1]
            or book.traded != fill[3]*fill[5] or not 0 < book.traded <= SEAT
        ):
            raise ValueError("unmatched peer execution")
        receipt.update(price=fill[5], principal=book.traded)
    if "blocked" in row:
        return dict(receipt, blocked=row["blocked"], completed_closes=row["completed_closes"])
    if (
        row["pending"] or row["journal"]["exits"] or row["fund_pnl"]
        or row["trades"] != len(book.fills)
        or book.equity[-1] != CAPITAL+row["stock_pnl"]
        or not book.fills and (row["stock_pnl"] or book.holdings)
    ):
        raise ValueError("unmatched single-seat accounting")
    return dict(
        receipt, net=book.equity[-1], pnl=row["stock_pnl"], cash=row["cash"],
        marked=book.stock_mv, receivable=book.stocks.receivable, fees=row["fees"],
        friction=row["friction"], dividends=row["stock_gross"], tax=row["tax"],
        pending_tax=row["pending_tax"], grants=row["grants"], actions_sha256=row["stock_actions"],
    )


def _settle(legs, days):
    result = {}
    for key in SCENARIOS:
        a, b = (_leg(*legs[key, side], days) for side in SIDES)
        pair = dict(quality=a, peer=b)
        if "blocked" not in a and "blocked" not in b:
            pair["delta"] = (a["net"]-b["net"])/SEAT
            if a["filled"] and b["filled"]:
                pair["per_principal"] = a["pnl"]/a["principal"]-b["pnl"]/b["principal"]
        result[key] = pair
    return result


def _replay(h, menus, events, issuer, progress):
    days, entering = list(menus), defaultdict(list)
    processed, batches, active, outputs = 0, [], {}, {}
    for n, event in enumerate(events):
        if not event["tail"]:
            entering[event["index"]].append(n)
    if not entering:
        return {}, []

    def required():
        return set().union(*(
            book.required() for legs in active.values() for book, _ in legs.values()
        ))

    for batch in study.venue.batches(
        h, required, start=days[0], distribution=issuer, extra_stocks=menus,
    ):
        batches.append(batch.proof)
        for day in batch.days:
            if processed >= len(days) or day != days[processed]:
                raise ValueError("changed peer market calendar")
            market = batch.day(day)
            if market.day != day:
                raise ValueError("changed peer auction day")
            study._eligible(market, menus[day])
            for n in entering.get(processed, ()):
                active[n] = _start(events[n], menus[day], h.funds)
            for n, legs in list(active.items()):
                _step(legs, market)
                start = events[n]["index"]
                if processed == start+HORIZON:
                    if str(day) != str(events[n]["through"]):
                        raise ValueError("peer observation horizon changed")
                    outputs[n] = _settle(legs, days[start:processed+1])
                    del active[n]
            processed += 1
        if progress:
            progress(processed, batch.days[-1], len(outputs))
    if active or processed != len(days) or len(outputs) != sum(map(len, entering.values())):
        raise ValueError("incomplete peer batch coverage")
    return outputs, batches


def _mean(values):
    return sum(values, D())/len(values) if values else None


def _names(event):
    return tuple(event[k]["symbol"] for k in SIDES)


def _values(rows, key, field):
    """One event per company-year. Weight industries within years, then years."""
    cells, company, raw = defaultdict(list), defaultdict(set), []
    for i, (event, pairs) in enumerate(rows):
        group = "bank" if event["route"] == "bank" else event["industry"]
        cell = str(event["year"]), group
        cells[cell].append(i)
        raw.append(pairs[key][field])
        for s in _names(event):
            company[s].add(i)

    def periods(drop=frozenset(), route=None):
        by_year = defaultdict(list)
        for (year, industry), indices in cells.items():
            if route and (route == "bank") != (industry == "bank"):
                continue
            values = [raw[i] for i in indices if i not in drop]
            if values:
                by_year[year].append(_mean(values))
        return {year: _mean(values) for year, values in by_year.items()}

    years = periods()
    leave_year = {y: _mean([v for k, v in years.items() if k != y]) for y in years}
    leave_name = {
        s: _mean(periods(drop).values()) for s, drop in sorted(company.items())
    }
    purged = {k: v for k, v in leave_name.items() if v is not None}
    worst = min(purged.values(), default=None)
    routes = {k: periods(route=k) for k in ROUTES}
    return dict(
        n=len(raw), mean=_mean(years.values()), median=median(raw) if raw else None,
        positive=sum(v > 0 for v in raw), negative=sum(v < 0 for v in raw),
        equal=sum(v == 0 for v in raw), yearly=years,
        routes={k: _mean(v.values()) for k, v in routes.items()}, route_years=routes,
        leave_year=leave_year, leave_company_sha256=digest(leave_name),
        worst_leave_company=worst, worst_omissions=[k for k, v in purged.items() if v == worst],
        not_positive_without=[k for k, v in leave_name.items() if v is None or v <= 0],
    )


def _concentration(rows):
    return dict(
        events=len(rows), companies=dict(Counter(s for e, _ in rows for s in _names(e))),
        fiscal_years=dict(Counter(str(e["fiscal_year"]) for e, _ in rows)),
        signal_years=dict(Counter(str(e["year"]) for e, _ in rows)),
        routes=dict(Counter(e["route"] for e, _ in rows)),
    )


def _coverage(schedule, rows, common, both):
    blocked, orders = Counter(), Counter()
    settled, fills = Counter(), defaultdict(Counter)
    for _, pairs in rows:
        for label in ("strict", "supplemental"):
            group = [p for k, p in pairs.items() if k.startswith(label+"_")]
            settled[label] += all("delta" in p for p in group)
        for key, pair in pairs.items():
            for side in SIDES:
                leg = pair[side]
                orders[leg["outcome"]] += 1
                if "blocked" in leg:
                    blocked[leg["blocked"]] += 1
            if "delta" in pair:
                a, b = (pair[s]["filled"] for s in SIDES)
                label = ("both" if b else "quality_only") if a else ("peer_only" if b else "none")
                fills[key][label] += 1
    populations = {}
    for route in ROUTES:
        counts = schedule["totals"][route]
        populations[route] = dict(
            changed_days=counts["changed_days"], paired=counts["paired"],
            tail=counts.get("tail", 0), mature=sum(e["route"] == route for e, _ in rows),
            common=sum(e["route"] == route for e, _ in common),
            both=sum(e["route"] == route for e, _ in both),
        )
    return dict(
        mature=len(rows), complete_per_settlement=dict(settled), fills=dict(fills),
        executed_or_rejected_legs=dict(orders), interrupted_legs=dict(blocked),
        routes=populations, common=_concentration(common), both_filled=_concentration(both),
    )


def _status(plan, coverage, metrics):
    if not any(v["different"] for v in plan["totals"].values()):
        return "no_disagreement"
    if not plan["events"]:
        return "no_pair"
    if not coverage["mature"]:
        return "all_right_censored"
    if not coverage["common"]["events"]:
        return "no_common_complete"
    if not coverage["both_filled"]["events"]:
        return "no_common_double_fill"
    if len(coverage["both_filled"]["signal_years"]) < 3:
        return "insufficient_signal_years"
    checks = [v for scenario in metrics.values() for v in scenario.values()]
    if any(m["mean"] <= 0 for m in checks):
        return "nonpositive_increment"
    if any(
        m["not_positive_without"] or any(v is None or v <= 0 for v in m["leave_year"].values())
        for m in checks
    ):
        return "unstable_increment"
    return "positive_historical_diagnostic_only"


def _summarize(plan, outputs):
    if set(outputs) != {i for i, e in enumerate(plan["events"]) if not e["tail"]}:
        raise ValueError("unexpected tail, missing or duplicate peer event")
    rows = [(plan["events"][i], outputs[i]) for i in sorted(outputs)]
    if any(pairs.keys() != SCENARIOS.keys() for _, pairs in rows):
        raise ValueError("missing a cost or settlement scenario")
    common = [(e, p) for e, p in rows if all("delta" in v for v in p.values())]
    both = [(e, p) for e, p in common if all("per_principal" in v for v in p.values())]
    metrics = {
        key: dict(
            seat=_values(common, key, "delta"),
            per_principal=_values(both, key, "per_principal"),
        )
        for key in SCENARIOS
    }
    coverage = _coverage(plan, rows, common, both)
    return dict(status=_status(plan, coverage, metrics), coverage=coverage, metrics=metrics)


def diagnose(h, menus, enriched, benriched, cfg, bcfg, *, progress=None):
    """Run one market pass and return only JSON-safe aggregates and paired event proofs."""
    study.verify_plan()
    days = list(menus)
    args = menus, enriched, benriched, cfg, bcfg
    plan = schedule(*args)
    h.verify_derived()
    tariffs = [t.contract() for t in base.orders.HUAXIN]
    if (
        h.days[-len(days):] != days
        or digest(h.proof) != base.report.panel.INPUT_SHA
        or h.funds.sha256 != h.proof["funds"]
        or digest(rights._panel(days, h, menus)) != base.PANEL
        or base.report.paired._digest(tariffs) != base.report.paired.PERSONAL_FEES
        or CAPITAL*base.orders.SEAT != SEAT
    ):
        raise ValueError("changed personal cost, account or market proof")
    issuer = None
    if any(not event["tail"] for event in plan["events"]):
        issuer = study.distribution.load_distribution()
        if issuer.sha256 != study.PRICE_PROOF:
            raise ValueError("issuer action proof changed")
    with localcontext(Context(prec=28)):
        outputs, batches = _replay(h, menus, plan["events"], issuer, progress)
        summary = _summarize(plan, outputs)
    h.verify()
    if (
        (issuer is not None and issuer != study.distribution.load_distribution())
        or digest(h.proof) != base.report.panel.INPUT_SHA
        or digest(rights._panel(days, h, menus)) != base.PANEL
        or schedule(*args) != plan
    ):
        raise ValueError("changed peer evidence during replay")
    evidence = [
        dict(event_index=i, scenarios=outputs[i]) for i in sorted(outputs)
    ]
    return encoded(dict(
        **plan, summary=summary, paths=evidence, paths_sha256=digest(evidence),
        capital=CAPITAL, seat=SEAT, tariffs=tariffs, market_sha256=digest(h.proof),
        book_version=study.ledger.VERSION, fill_version=base.orders.VERSION,
        issuer_sha256=issuer.sha256 if issuer else None, batches=batches,
    ))
