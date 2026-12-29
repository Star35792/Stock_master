"""Frozen two-report, same-company and same-industry falsification. In memory only."""

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from decimal import Context, Decimal as D, localcontext
from fractions import Fraction as F
from math import comb
from statistics import median

from scripts.research import (
    annual_peer_selection as peers,
    bank_stock_market as banks,
    disclosed_stock_market as ordinary,
    pure_entry_counterfactual as timing,
)

PLAN = "20261228-2047-annual-disclosure-increment"
VERSION = "annual_disclosure_increment_v1"
WINDOW = 60
MINIMUM = dict(years=3, events=30, up=10, down=10, symbols=10)
MIN_PER_SIDE_YEAR = 2
ROUTES = {
    "ordinary": (ordinary, peers.annual, ordinary.policy.ORDINARY, ("income", "value")),
    "bank": (banks, peers.banks, banks.policy.BANKS, ("income",)),
}
filings, digest, encoded = ordinary.filings, peers.digest, peers.encoded
PARENT = ordinary.policy.PARENT


def _verify(h, menus, markets, rules):
    # No load(), prepare() on market adapters, or History.verify(): these do I/O.
    h.verify_derived()
    timing._market(h, menus)
    enhanced, clocks = {}, {}
    for route, (adapter, replay, _, _) in ROUTES.items():
        market, cfg = markets[route], rules[route]
        provenance = cfg["filing_provenance"]
        clock = timing._clock(cfg)
        strict, local = adapter.project(menus, market, strict=True)
        reports, reconstructed = adapter.project(menus, market, strict=False)
        proof = market.proof
        if (
            any(strict.values()) or local["documents"] or proof["issues"].get("uncollected")
            or route == "ordinary" and not replay.notices.valid_screen(proof)
            or proof["stock_years"] != len(market.directory)
            or provenance["shortlist_scope_sha256"] != adapter.SCOPE
            or digest({k: provenance[k] for k in proof}) != digest(encoded(proof))
            or digest(local) != digest(provenance["local_clock"])
            or digest(reconstructed) != digest(provenance["reconstructed"])
        ):
            raise ValueError("different original, scope, strict clock or reconstructed projection")
        enhanced[route], _ = replay.prepare(menus, reports)
        clocks[route] = dict(
            clock, verified=market.verified, earliest_receipt=proof["earliest_receipt"],
            reconstructed_documents=reconstructed["documents"],
            receipts_sha256=proof["receipts_sha256"], values_sha256=proof["values_sha256"],
            scope_sha256=proof["scope_sha256"], issues=proof["issues"],
        )
    sources = peers._verify(
        menus, enhanced["ordinary"], enhanced["bank"], rules["ordinary"], rules["bank"],
    )
    return dict(sources, history_sha256=digest(h.proof), clocks=clocks)


def _first(menus, route):
    _, _, labels, queues = ROUTES[route]
    first = {}
    for day, menu in menus.items():
        for queue in queues:
            for pick in menu.close[queue]:
                if pick.industry in labels:
                    first.setdefault(pick.symbol, day)
    return first


def _receipt(origin):
    return dict(
        fiscal_year=origin.report.year, published=origin.day, received=origin.received,
        batch_id=origin.batch_id, sha256=origin.sha256,
    )


def _compare(row, old, new):
    """Never substitute a newly restated comparative for the original observation."""
    a, b = old.report, new.report
    if row["route"] == "bank":
        if a.basis != "group" or b.basis != "group":
            raise ValueError("unmatched bank basis")
        fields = filings.BANK_CURRENT
        prior = {f: getattr(b, "prior_"+f) for f in fields}
    else:
        fields = filings.CURRENT
        prior = {f: b.prior.get(a.year, {}).get(f) for f in filings.COMPARABLE}
    before, after = ({f: getattr(report, f) for f in fields} for report in (a, b))
    values = [*before.values(), *after.values(), *prior.values()]
    if any(x is not None and (not isinstance(x, D) or not x.is_finite()) for x in values):
        raise ValueError("invalid financial measurement")
    delta = {
        f: None if before[f] is None or x is None else x-before[f] for f, x in prior.items()
    }
    row.update(
        previous=before, current=after, comparative=prior, comparative_minus_previous=delta,
        differences=[f for f, d in delta.items() if d is not None and d != 0],
    )
    if None in before.values() or None in after.values():
        return "missing_current"
    if None in prior.values():
        return "missing_comparable"
    if row["differences"]:
        return "different_comparable"
    change = after[PARENT]-before[PARENT]
    row.update(
        change=change, side="up" if change > 0 else "down" if change < 0 else "flat",
        previous_loss=before[PARENT] < 0, current_loss=after[PARENT] < 0,
    )
    return "flat" if not change else None


def _visible(row, market, p, t):
    s, y = row["symbol"], row["fiscal_year"]
    records = {}
    for key, year, day in (("old", y-1, p), ("new", y, t)):
        status, origin = market.status(s, day, strict=False)
        local, strict = market.status(s, day, strict=True)
        if strict is not None:
            raise ValueError("new strict evidence requires a separate protocol")
        event = market.directory.get((s, year))
        row[key+"_local"] = local
        if origin is not None and origin.report.year != year:
            status = "nonadjacent"
        if event is None:
            status = "outside_scope"
        elif event.day is not None and (event.day.year != year+1 or event.day.month > 4):
            status = "late_or_invalid_year"
        elif event.invalidated is not None and event.invalidated < t:
            status = "superseded"
        row[key+"_status"] = status
        if status != "available":
            continue
        if (
            origin is None or origin is not market.originals[s, year] or origin.day != event.day
            or origin.day >= day or origin.report.symbol != s or event.status != "matched"
        ):
            raise ValueError("inconsistent original or notice identity")
        records[key] = origin
        row[key] = _receipt(origin)
    for key in ("new", "old"):
        if key not in records:
            return key+"_"+row[key+"_status"]
    if row["old"]["batch_id"] == row["new"]["batch_id"] or (
        row["old"]["sha256"] == row["new"]["sha256"]
    ):
        raise ValueError("duplicate evidence for two fiscal years")
    return _compare(row, records["old"], records["new"])


def _industry(menu, symbol):
    w = menu.close.watch.get(symbol)
    return None if w is None or w.liq_rank is None else w.industry


def _return(menu, symbol):
    trend = menu.close.trends.get(symbol)
    value = trend[1] if trend else None
    return value if isinstance(value, D) and value.is_finite() and value >= -1 else None


def _qualify(row, days, menus, market, first, reserved):
    s, published = row["symbol"], row["published"]
    if published is None:
        return "undated"
    if published < days[0]:
        return "before_panel"
    i, j = bisect_left(days, published)-1, bisect_right(days, published)
    if i < 0 or j >= len(days):
        return "no_prior_close" if i < 0 else "no_signal_close"
    p, t = days[i], days[j]
    row.update(
        prior_close=p, signal=t, year=t.year, first_tracked=first.get(s),
        start=days[i-WINDOW] if i >= WINDOW else None,
        through=days[j+WINDOW] if j+WINDOW < len(days) else None,
    )
    if s not in first or first[s] > p:
        return "not_tracked_before_notice"
    issue = _visible(row, market, p, t)
    if issue:
        return issue
    if row["start"] is None or row["through"] is None:
        return "short_history" if row["start"] is None else "right_censored"
    industry = _industry(menus[p], s)
    if industry not in ROUTES[row["route"]][2] or _industry(menus[t], s) != industry:
        return "outside_pool_or_changed_industry"
    row["industry"] = industry
    controls = sorted(
        other for other, d in first.items() if other != s and d <= p
        and _industry(menus[p], other) == industry == _industry(menus[t], other)
    )
    row["controls"] = controls
    if not controls:
        return "no_control"
    if s in reserved:
        year, end = reserved[s]
        if year == t.year:
            return "repeat_company_year"
        if end >= row["start"]:
            return "overlap"
    # Reserve before observing future completeness, not just among survivors.
    reserved[s] = t.year, row["through"]
    for key, day in (("before", p), ("after", row["through"])):
        missing = [name for name in (s, *controls) if _return(menus[day], name) is None]
        if missing:
            row["missing"] = missing
            return "incomplete_"+key
    return "complete"


def _gate(events):
    by_year = defaultdict(Counter)
    for row in events:
        if row["status"] == "complete":
            by_year[row["year"]][row["side"]] += 1
    years = sorted(y for y, c in by_year.items() if min(c["up"], c["down"]) >= MIN_PER_SIDE_YEAR)
    for row in events:
        row["included"] = row["status"] == "complete" and row["year"] in years
    chosen = [e for e in events if e["included"]]
    if len({(e["symbol"], e["year"]) for e in chosen}) != len(chosen):
        raise ValueError("repeated signal year")
    counts = dict(
        years=len(years), events=len(chosen), symbols=len({e["symbol"] for e in chosen}),
        up=sum(e["side"] == "up" for e in chosen), down=sum(e["side"] == "down" for e in chosen),
    )
    failed = [key for key in MINIMUM if counts[key] < MINIMUM[key]]
    return dict(
        minimum=MINIMUM, per_side_per_year=MIN_PER_SIDE_YEAR, counts=counts,
        years=years, complete_by_year={
            str(y): dict(up=c["up"], down=c["down"], retained=y in years)
            for y, c in sorted(by_year.items())
        }, failed=failed, passed=not failed, finite_95_possible=len(years) >= 6,
    )


def _audit(menus, markets):
    days = list(menus)
    first = {route: _first(menus, route) for route in markets}
    events = [
        dict(route=route, symbol=s, fiscal_year=y, published=e.day, notice=e.status)
        for route, market in markets.items() for (s, y), e in market.directory.items()
    ]
    events.sort(key=lambda e: (
        e["published"] or days[0], e["symbol"], e["fiscal_year"], e["route"],
    ))
    reserved = {}
    for row in events:
        route = row["route"]
        row["status"] = _qualify(row, days, menus, markets[route], first[route], reserved)
    gate = _gate(events)
    coverage = {}
    for route, market in markets.items():
        rows = [e for e in events if e["route"] == route]
        coverage[route] = dict(
            tracked=len(first[route]), stock_years=len(rows), originals=len(market.originals),
            statuses=dict(Counter(e["status"] for e in rows)),
            fields_differ=dict(Counter(k for e in rows for k in e.get("differences", ()))),
            both_documents=sum("old" in e and "new" in e for e in rows),
            exact_comparisons=sum("side" in e for e in rows),
            complete=sum(e["status"] == "complete" for e in rows),
            included=sum(e["included"] for e in rows),
            included_by_industry=dict(Counter(e["industry"] for e in rows if e["included"])),
        )
    return events, coverage, gate


def _interval(values):
    # Idealised independent continuous annual blocks only. No stock-day resampling.
    n = len(values)
    pos, neg = sum(v > 0 for v in values), sum(v < 0 for v in values)
    nz = pos+neg
    p = min(F(1), F(2*sum(comb(nz, j) for j in range(min(pos, neg)+1)), 2**nz)) if nz else None
    probability = 1-F(2, 2**n)
    bounds = [min(values), max(values)]
    return dict(
        median=median(values), mean=sum(values)/n, years=n,
        positive=pos, negative=neg, zero=n-nz, sign_p_two_sided=p,
        conditional_range=bounds, conditional_coverage=probability,
        interval_95=bounds if probability >= F(95, 100) else None,
    )


def _one(event, menus, index):
    result = dict(
        event_index=index, symbol=event["symbol"], year=event["year"], side=event["side"],
    )
    for key, day in (("pre", event["prior_close"]), ("post", event["through"])):
        own = F(_return(menus[day], event["symbol"]))
        fixed = [(s, _return(menus[day], s)) for s in event["controls"]]
        other = median([F(v) for _, v in fixed])
        result[key] = dict(
            own=own, peer_median=other, relative=own-other, controls_sha256=digest(fixed),
        )
    return result


def _annual(rows):
    by_year = defaultdict(list)
    for row in rows:
        by_year[row["year"]].append(row)
    estimates = {}
    for year, events in sorted(by_year.items()):
        sides = {}
        for side in ("up", "down"):
            members = [r for r in events if r["side"] == side]
            if not members:
                raise ValueError("missing side of frozen year")
            sides[side] = dict(
                symbols=len(members),
                **{k: sum(r[k]["relative"] for r in members)/len(members)
                   for k in ("pre", "post")},
            )
        pre, post = (sides["up"][k]-sides["down"][k] for k in ("pre", "post"))
        estimates[str(year)] = dict(**sides, pre=pre, post=post, increment=post-pre)
    return estimates


def _estimate(menus, events):
    rows = [_one(e, menus, i) for i, e in enumerate(events) if e["included"]]
    annual = _annual(rows)
    contrasts = ("pre", "post", "increment")
    summary = {k: _interval([a[k] for a in annual.values()]) for k in contrasts}
    sensitivities = {}
    for key in ("symbol", "year"):
        cases = {}
        for value in sorted({e[key] for e in rows}):
            kept = _annual([e for e in rows if e[key] != value])
            cases[str(value)] = {k: median([a[k] for a in kept.values()]) for k in contrasts}
        sensitivities[key] = cases
    failed = []
    for k in ("post", "increment"):
        check = summary[k]
        if check["median"] <= 0:
            failed.append(k+"_median")
        if check["interval_95"] is None:
            failed.append(k+"_insufficient_years")
        elif check["interval_95"][0] <= 0:
            failed.append(k+"_lower_bound")
        for key, cases in sensitivities.items():
            if any(v[k] <= 0 for v in cases.values()):
                failed.append(k+"_leave_one_"+key)
    return dict(
        records=rows, annual=annual, summary=summary, leave_one_out=sensitivities,
        primary="median_annual_increment", failed=failed, further_study_only=not failed,
        independent_years_verified=False, conditional_only=True,
    )


def _prices(value):
    # Compute the sign, statistics and sensitivity with exact fractions. Round
    # non-terminating ratios only when serializing, never before applying gates.
    if isinstance(value, F):
        return D(value.numerator)/D(value.denominator)
    if isinstance(value, dict):
        return {k: _prices(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_prices(v) for v in value]
    return value


def _run(h, menus, market, bmarket, cfg, bcfg, *, estimate):
    markets = dict(ordinary=market, bank=bmarket)
    sources = _verify(h, menus, markets, dict(ordinary=cfg, bank=bcfg))
    with localcontext(Context(prec=48)):
        events, counts, gate = _audit(menus, markets)
        result = dict(
            **peers.FLAGS, plan=PLAN, version=VERSION, window=WINDOW,
            price_association_only=True, executable_pnl=False,
            sources=sources, coverage=counts, gate=gate,
            events=events, events_sha256=digest(encoded(events)),
            status="coverage_only" if gate["passed"] else "insufficient_coverage",
        )
        if estimate and gate["passed"]:
            estimates = _prices(_estimate(menus, events))
            result.update(
                estimates=estimates, estimates_sha256=digest(encoded(estimates)),
                status="further_study_only" if not estimates["failed"] else "not_confirmed",
            )
        return encoded(result)


def coverage(h, menus, market, bmarket, cfg, bcfg):
    """Stage one only. Never estimate any response even when enough pairs exist."""
    return _run(h, menus, market, bmarket, cfg, bcfg, estimate=False)


def diagnose(h, menus, market, bmarket, cfg, bcfg):
    """Both stages if eligible. No database, local archive, network or order access."""
    return _run(h, menus, market, bmarket, cfg, bcfg, estimate=True)
