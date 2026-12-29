"""Q1/Q3 release-day coverage only. No stock return or alternate trade is generated."""

import json
import re
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Context, Decimal as D, localcontext
from hashlib import sha256

from scripts.research import replay_pure_peer as peer

PLAN = "20261228-2223-pure-stock-quarterly-scope"
VERSION = "pure_quarter_signals_v1"
CODES = "e882e55a7dfd6cdc5fd071120675dd79a48002350a4f855171ed0d22626d160c"
DATES = "e0cb2549072be4846bd8ba8fc1e14340f71c70fbe8a443aa2113fa6289a34821"
_SHA = re.compile("[a-f0-9]{64}")
_BANKS = frozenset(("银行Ⅱ", "申万-4801"))
_FIELDS = ("parent_holder_net_profit", "adjusted_parent_profit")
_LAYERS = tuple(peer._name(*case) for case in peer.LAYERS)
study, encoded, digest = peer.study, peer.encoded, peer.digest


@dataclass(frozen=True, slots=True)
class Quarter:
    """One market-projected issuer quarter, including explicit gaps and exclusions.

    Prices are absent. Dates denote Shanghai calendar dates. The prior_* receipt fields
    identify an independently used or cross-checked original, never a later annual report.
    """

    symbol: str
    year: int
    quarter: int
    status: str
    day: date | None = None
    invalidated: date | None = None
    received: date | None = None
    verified: date | None = None
    batch_id: int | None = None
    pdf_sha256: str | None = None
    parent_holder_net_profit: D | None = None
    adjusted_parent_profit: D | None = None
    prior_parent_holder_net_profit: D | None = None
    prior_adjusted_parent_profit: D | None = None
    prior_sources: tuple[str, ...] = ()
    prior_day: date | None = None
    prior_batch_id: int | None = None
    prior_pdf_sha256: str | None = None
    prior_invalidated: date | None = None
    evidence_sha256: str | None = None
    bank: bool | None = None


def _hash(value):
    return sha256(json.dumps(
        value, sort_keys=True, ensure_ascii=False, allow_nan=False, default=str,
        separators=(",", ":"),
    ).encode()).hexdigest()


def projection_sha256(rows):
    """A stable digest that includes the directory key, clock, sourcing and exclusions."""
    return _hash([(key, asdict(rows[key])) for key in sorted(rows)])


def _end(year, quarter):
    return date(year, 3, 31) if quarter == 1 else date(year, 9, 30)


def _receipt(batch, sha):
    return type(batch) is int and batch > 0 and bool(_SHA.fullmatch(sha or ""))


def _check_item(rows, key):
    item = rows[key]
    if (
        not isinstance(item, Quarter) or (item.symbol, item.year, item.quarter) != key
        or type(item.year) is not int or type(item.quarter) is not int
        or item.quarter not in (1, 3) or not 2020 <= item.year <= 2026
        or not isinstance(item.status, str) or not item.status.strip()
        or item.bank is not None and type(item.bank) is not bool
        or any(stamp is not None and type(stamp) is not date for stamp in (
            item.day, item.received, item.verified, item.invalidated, item.prior_day,
            item.prior_invalidated,
        ))
    ):
        raise ValueError("invalid quarterly projection key, status or date")
    for name in _FIELDS:
        for value in (getattr(item, name), getattr(item, "prior_"+name)):
            if value is not None and (not isinstance(value, D) or not value.is_finite()):
                raise ValueError("quarterly amounts must be finite Decimal values")
    if item.status != "comparable":
        return
    if (
        not (item.day and item.received and item.verified)
        or not _end(item.year, item.quarter) < item.day <= item.received <= item.verified
        or item.invalidated is not None and item.invalidated < item.day
        or not _receipt(item.batch_id, item.pdf_sha256)
        or not _SHA.fullmatch(item.evidence_sha256 or "")
        or type(item.prior_sources) is not tuple or len(item.prior_sources) != 2
        or not set(item.prior_sources) <= {"current", "previous"}
        or any(
            getattr(item, name) is None or getattr(item, "prior_"+name) is None
            for name in _FIELDS
        )
    ):
        raise ValueError("unverified quarterly source, amount or first-publication clock")
    linked = any(x is not None for x in (
        item.prior_day, item.prior_batch_id, item.prior_pdf_sha256, item.prior_invalidated,
    ))
    if "previous" in item.prior_sources and not linked:
        raise ValueError("missing prior-quarter original")
    if not linked:
        return
    earlier = rows.get((item.symbol, item.year-1, item.quarter))
    if (
        earlier is None or not item.prior_day
        or not _end(item.year-1, item.quarter) < item.prior_day <= item.received
        or item.prior_invalidated is not None and item.prior_invalidated < item.prior_day
        or not _receipt(item.prior_batch_id, item.prior_pdf_sha256)
        or item.prior_batch_id == item.batch_id or item.prior_pdf_sha256 == item.pdf_sha256
        or (earlier.day, earlier.batch_id, earlier.pdf_sha256, earlier.invalidated)
        != (item.prior_day, item.prior_batch_id, item.prior_pdf_sha256, item.prior_invalidated)
    ):
        raise ValueError("mismatched same-season original or invalidation")
    for name, source in zip(_FIELDS, item.prior_sources, strict=True):
        value = getattr(earlier, name)
        if (
            source == "previous" and value is None
            or value is not None and value != getattr(item, "prior_"+name)
        ):
            raise ValueError("conflicting same-quarter monetary evidence")


def _projection(market, market_sha256):
    rows, proof = market.rows, market.proof
    symbols = sorted({s for s, _, _ in rows})
    receipt = _hash(proof)
    if (
        len(symbols) != 138 or _hash(symbols) != CODES
        or set(rows) != {(s, y, q) for s in symbols for y in range(2020, 2027) for q in (1, 3)}
        or proof.get("plan") != PLAN or proof.get("research_only") is not True
        or proof.get("diagnostic_only") is not True or proof.get("pit_verified") is not False
        or proof.get("rows_sha256") != projection_sha256(rows)
        or market_sha256 is not None and receipt != market_sha256
    ):
        raise ValueError("changed quarterly market, company grid or provenance")
    for key in rows:
        _check_item(rows, key)
    return receipt


def _direction(item):
    prior = tuple(getattr(item, "prior_"+name) for name in _FIELDS)
    now = tuple(getattr(item, name) for name in _FIELDS)

    def state(values):
        return "positive" if min(values) > 0 else "nonpositive" if max(values) <= 0 else "mixed"

    p, n = state(prior), state(now)
    cross = {
        ("positive", "nonpositive"): "deterioration",
        ("nonpositive", "positive"): "recovery",
    }.get((p, n), "other")
    signed = tuple((a > b)-(a < b) for a, b in zip(now, prior, strict=True))
    change = {(1, 1): "up", (-1, -1): "down", (0, 0): "flat"}.get(
        signed, "one_equal" if 0 in signed else "opposite",
    )
    return dict(
        prior=p, current=n, cross=cross, change=change, zero=0 in (*prior, *now),
        still_positive_down=p == n == "positive" and change == "down",
        narrower_loss=max((*prior, *now)) < 0 and change == "up",
    )


def _available(item, day, *, strict):
    if item.status != "comparable":
        return "unknown"
    if item.day >= day or item.prior_day is not None and item.prior_day >= day:
        return "not_yet_public"
    if any(
        stamp is not None and stamp < day
        for stamp in (item.invalidated, item.prior_invalidated)
    ):
        return "invalidated"
    if strict and (item.received >= day or item.verified >= day):
        return "not_locally_verified"
    return "available"


def _clock(item, calendar, start):
    """Use the full verified calendar, not a clipped view that moves an old release forward."""
    stamp = item.day
    if stamp is None:
        return None, "undated"
    if stamp < calendar[0]:
        return None, "before_calendar"
    index = bisect_right(calendar, stamp)
    if index == len(calendar):
        return None, "not_mature"
    d = calendar[index]
    return d, "before_sample" if d < start else "last_close" if d == calendar[-1] else "actionable"


def _schedule(rows, calendar, start):
    if (
        not calendar or not all(type(d) is date for d in calendar)
        or list(calendar) != sorted(set(calendar)) or start not in calendar
    ):
        raise ValueError("unverified quarterly event calendar")
    timeline, records = defaultdict(list), []
    for key in sorted(rows):
        item = rows[key]
        day, timing = _clock(item, calendar, start)
        known = _available(item, day, strict=False) if day else "no_close"
        local = _available(item, day, strict=True) if day else "no_close"
        event = dict(
            symbol=item.symbol, year=item.year, quarter=item.quarter, status=item.status,
            announced=item.day, day=day, timing=timing, reconstructed=known, actual=local,
            batch_id=item.batch_id, prior_batch_id=item.prior_batch_id,
            sources=item.prior_sources, evidence_sha256=item.evidence_sha256,
            row_sha256=_hash(asdict(item)), bank=item.bank,
        )
        if timing in ("actionable", "last_close"):
            timeline[day].append(event)
            if known == "available":
                event["direction"] = _direction(item)
        records.append(event)
    return timeline, records


def _counter(values):
    return dict(sorted(Counter(values).items()))


def _clock_summary(records):
    result = dict(target=len(records))
    for k in ("status", "timing", "reconstructed", "actual"):
        result[k] = _counter(x[k] for x in records)
    for k in ("reconstructed", "actual"):
        result[k+"_actionable"] = sum(
            x[k] == "available" and x["timing"] == "actionable" for x in records
        )
    return result


def schedule(h, market, *, market_sha256=None):
    """In-memory freshness census. This never loads stores or evaluates any returns."""
    if (
        len(h.days) < study.venue.SAMPLE
        or digest(h.days[-study.venue.SAMPLE:]) != h.proof["common_calendar"]
    ):
        raise ValueError("different quarterly trading calendar")
    proof = _projection(market, market_sha256)
    _, records = _schedule(market.rows, h.days, h.days[-study.venue.SAMPLE])
    return dict(
        plan=PLAN, market_sha256=proof, rows_sha256=market.proof["rows_sha256"],
        **_clock_summary(records), research_only=True, diagnostic_only=True, pit_verified=False,
    )


def _starts(menus):
    """Procurement dates are descriptive. They never filter a session or an H position."""
    first = {}
    for d, menu in menus.items():
        for arm in ("income", "value"):
            for p in menu.close[arm]:
                if p.industry in peer.rights.disclosures.ORDINARY or (
                    arm == "income" and p.industry in _BANKS
                ):
                    first.setdefault(p.symbol, d)
    return first


def _rank(close, arm, s):
    return next((i for i, p in enumerate(close[arm], 1) if p.symbol == s), None)


def _market_state(session, s, selected, owned):
    """Only information at today's close. A reserved lot is not an opening fill."""
    if not selected and not owned:
        return dict(status="outside_application")
    if not session.listed(s):
        return dict(status="not_listed")
    status = session.policy.status.get((s, session.day))
    if status not in ("normal", "st", "star_st"):
        return dict(status=status or "unknown_status")
    try:
        bar, _ = session.record(s)
        if bar is None:
            return dict(status="suspended")
        upper, lower = session.reservation(s)
    except study.ledger.UnsettledStockAction:
        return dict(status="unverified_close")
    rules = peer.policy.orders
    lot = {}
    for stress in (False, True):
        key = "stress" if stress else "base"
        lot[key] = False if upper is None else bool(rules.buy(
            stress, s, session.day, upper, study.ledger.INITIAL*rules.SEAT,
            tariffs=rules.HUAXIN,
        )[0])
    return dict(
        status=status, buy_limit=upper is not None, sell_limit=lower is not None,
        initial_seat_lot=lot,
    )


def _positions(group):
    return tuple(
        None if p.book.failure or len(p.book.days) <= p.book.setup.offset
        else dict(p.book.holdings)
        for p in group.probes
    )


def _held(s, snapshots):
    """Each bit refers to an actual household in one fixed settlement/cost layer."""
    evidence, aligned, terminal = [], [], []
    for index, (prior, now, last) in snapshots.items():
        before = [None if v is None else v.get(s, 0) for v in prior]
        after = [None if v is None else v.get(s, 0) for v in now]
        if not any(before) and not any(after):
            continue
        mask = sum(
            1 << i for i, (a, b) in enumerate(zip(before, after, strict=True)) if a and b
        )
        evidence.append(dict(group=index, before=before, after=after, mask=mask, terminal=last))
        if mask == 15:
            (terminal if last else aligned).append(index)
    return evidence, aligned, terminal


def _observe(event, session, menu, snapshots, groups):
    s, day = event["symbol"], session.day
    if event["day"] != day or menu.day != day:
        raise ValueError("quarterly observation shifted to another day")
    close = menu.close
    rank = _rank(close, "income", s)
    sector = session.industry(s)
    if rank is not None and sector != close["income"][rank-1].industry:
        raise ValueError("different quarterly B industry")
    positions, matched, censor = _held(s, snapshots)
    if event["timing"] == "last_close" and matched:
        raise ValueError("last sample close treated as tradable")
    label = None if sector in (None, "", study.venue.UNKNOWN) else sector
    bank = event["bank"]
    if bank is None:
        identity = "possible_bank" if sector in _BANKS else "unverified"
    else:
        identity = "bank" if bank else "nonbank"
        if label is not None and (label in _BANKS) != bank:
            identity = "label_conflict"
    years = sorted({
        groups[i].days[0].year for i in matched if not groups[i].continuous
    })
    state = _market_state(session, s, rank is not None, bool(positions))
    event.update(
        industry=label, identity=identity, rank=rank, value_rank=_rank(close, "value", s),
        holdings=positions, common=matched, censored=censor, launch_years=years,
        on_b=rank is not None, held=bool(matched),
        continuous=any(groups[i].continuous for i in matched), staggered=bool(years),
        held_any=any(v["mask"] and not v["terminal"] for v in positions),
        open_today=any(
            a == 0 and b for v in positions
            for a, b in zip(v["before"], v["after"], strict=True)
        ),
        market=state,
        company_action=(
            s in session.inputs.events.get(day, {}) if rank is not None or positions else None
        ),
    )


def _group_proofs(groups, original, scope):
    baseline = {
        (v["offset"], v["supplemental"], v["stress"]): v
        for v in original["continuous"]["accounts"]
        if v["name"] == peer.HOLD and v["interval"] == 60
    }
    cohorts = [g.proof(baseline) for g in groups]
    events = {
        name: [x for g in groups for x in g.common[name].values()] for name in scope["events"]
    }
    if (
        digest(cohorts) != scope["cohorts_sha256"] or digest(events) != scope["events_sha256"]
        or len(baseline) != 80
    ):
        raise ValueError("H observations, settlement or prior-only cohort changed")
    return [
        dict(index=i, group=g.label, start=g.days[g.offset], last=g.days[-1],
             blocked={k: v["blocked"] for k, v in item["layers"].items() if v["blocked"]})
        for i, (g, item) in enumerate(zip(groups, cohorts, strict=True))
    ]


def _replay(h, menus, days, distribution, original, scope, timeline, progress):
    # Same observations and market universe as the certified 2227 inspection. No D orders.
    groups = [
        peer._Cohort(h.funds, days, 0, i, continuous=True) for i in study.pairs.OFFSETS
    ] + [peer._Cohort(h.funds, days, i, 0, continuous=False) for i in peer.STARTS]
    position, batches, observed = 0, [], set()

    def active():
        return {
            i: g for i, g in enumerate(groups) if g.start <= position < g.start+len(g.days)
        }

    def required():
        return set().union(*(p.book.required() for g in active().values() for p in g.probes))

    for batch in study.venue.batches(
        h, required, start=days[0], distribution=distribution, extra_stocks=menus,
    ):
        if not batch.days or batch.days != days[position:position+len(batch.days)]:
            raise ValueError("different quarterly stock calendar")
        batches.append(batch.proof)
        for day in batch.days:
            market = batch.day(day)
            menu = study._eligible(market, menus[day])
            current, reports, snapshots = active(), timeline.get(day, ()), {}
            for index, group in current.items():
                if reports:
                    prior = _positions(group)
                group.step(market, menu)
                if reports:
                    snapshots[index] = prior, _positions(group), day == group.days[-1]
            for item in reports:
                _observe(item, market, menu, snapshots, groups)
                observed.add(day)
            position += 1
        if progress:
            progress(position, batch.days[-1], sum(
                bool(v.book.failure) for g in groups for v in g.probes
            ))
    if (
        position != len(days) or observed != set(timeline)
        or digest(batches) != scope["batches_sha256"]
    ):
        raise ValueError("quarterly replay did not match the original H market or coverage")
    return _group_proofs(groups, original, scope)


def _support(events):
    companies = sorted({e["symbol"] for e in events})
    years = sorted({int(str(e["day"])[:4]) for e in events})
    launches = sorted({y for e in events for y in e["launch_years"]})
    return dict(
        events=len(events), companies=companies, firms=len(companies), signal_years=years,
        staggered_years=launches, enough=len(companies) >= 10 and len(years) >= 3,
    )


def _primary(events):
    negative = [x for x in events if x["direction"]["cross"] == "deterioration"]
    positive = [x for x in events if x["direction"]["cross"] == "recovery"]
    down, up = _support(negative), _support(positive)
    held = _support([x for x in negative if x["held"]])
    checks = dict(
        deterioration=down["enough"], recovery=up["enough"], held=held["enough"],
        staggered_years=len(held["staggered_years"]) >= 4,
    )
    return dict(
        deterioration=down, recovery=up, held_deterioration=held,
        b_deterioration=_support([x for x in negative if x["on_b"]]),
        held_recovery=_support([x for x in positive if x["held"]]),
        b_recovery=_support([x for x in positive if x["on_b"]]),
        checks=checks, enough=all(checks.values()),
    )


def _peers(events):
    """A retrospective ceiling, never a decision-time pairing with a later disclosure."""
    buckets, excluded = defaultdict(lambda: {"up": [], "down": []}), Counter()
    for x in events:
        side = x["direction"]["change"]
        if side not in ("up", "down"):
            excluded[side] += 1
        elif not x["industry"] or x["identity"] == "label_conflict":
            excluded["unknown_or_conflicting_industry"] += 1
        else:
            buckets[x["year"], x["quarter"], x["industry"]][side].append(x["symbol"])
    years, labels, up, down = set(), set(), set(), set()
    counts, pairs = [], 0
    for (y, q, sector), sides in sorted(buckets.items()):
        n = min(len(sides["up"]), len(sides["down"]))
        if n:
            years.add(y)
            labels.add(sector)
            up.update(sides["up"])
            down.update(sides["down"])
        pairs += n
        counts.append(dict(
            year=y, quarter=q, industry=sector,
            up=len(sides["up"]), down=len(sides["down"]), possible=n,
        ))
        excluded["unpaired"] += abs(len(sides["up"])-len(sides["down"]))
    # Preserve the two historic bank labels at matching time. Do not count two sectors.
    sectors = {"银行Ⅱ" if label in _BANKS else label for label in labels}
    checks = dict(
        pairs=pairs >= 30, up=len(up) >= 10, down=len(down) >= 10,
        report_years=len(years) >= 3, industries=len(sectors) >= 3,
    )
    if excluded.total()+2*pairs != len(events):
        raise ValueError("unreconciled same-season diagnostic")
    return dict(
        observations=len(events), possible_pairs=pairs, excluded=dict(excluded),
        up_companies=sorted(up), down_companies=sorted(down), years=sorted(years),
        industries=sorted(sectors), groups=counts, checks=checks, enough=all(checks.values()),
    )


def _counts(events):
    known = [x for x in events if "direction" in x]
    return dict(
        observed=len(events), comparable=len(known), unknown=len(events)-len(known),
        selected=sum(x["on_b"] for x in events), held=sum(x["held"] for x in events),
        selected_comparable=sum(x["on_b"] for x in known),
        held_comparable=sum(x["held"] for x in known),
        crossings=_counter(x["direction"]["cross"] for x in known),
        change=_counter(x["direction"]["change"] for x in known),
        **{k: sum(x["direction"][k] for x in known)
           for k in ("zero", "still_positive_down", "narrower_loss")},
        mixed=sum("mixed" in (e["direction"]["prior"], e["direction"]["current"])
                  for e in known),
    )


def _application(events, flag):
    observed = [v for v in events if v[flag]]
    known = [v for v in observed if "direction" in v]
    residual = [v for v in known if v["direction"]["cross"] == "other"]
    return dict(
        counts=_counts(observed), available=_peers(known),
        excluding_crossings=_peers(residual),
        market_status=_counter(v["market"]["status"] for v in observed),
        company_actions=sum(v["company_action"] is True for v in observed),
        buy_fits_initial_seat={
            k: sum(v["market"].get("initial_seat_lot", {}).get(k, False) for v in observed)
            for k in ("base", "stress")
        },
        sell_limit=sum(v["market"].get("sell_limit", False) for v in observed),
    )


def summarize(records):
    """Read normalized records already linked to the certified H positions."""
    if len({(x["symbol"], x["year"], x["quarter"]) for x in records}) != len(records):
        raise ValueError("duplicate quarterly event")
    live = [v for v in records if v["timing"] == "actionable"]
    known = [v for v in live if v["reconstructed"] == "available"]
    if any(("direction" in v) != (v["reconstructed"] == "available") for v in live):
        raise ValueError("direction assigned to unavailable quarterly data")
    groups = defaultdict(list)
    for x in live:
        groups[x["year"], x["quarter"], x["industry"] or "unknown", x["identity"]].append(x)
    primary = _primary(known)
    selection, holding = _application(live, "on_b"), _application(live, "held")
    return dict(
        clock=_clock_summary(records), population=_counts(live), primary=primary,
        applications=dict(selection=selection, holding=holding),
        eligible_for_separate_plan=dict(
            primary=primary["enough"],
            selection=selection["available"]["enough"],
            holding=holding["available"]["enough"],
        ),
        original_start=dict(
            before_procurement_year=sum(x["before_procurement_year"] for x in records),
            before_first_list=sum(x["before_first_list"] is True for x in live),
        ),
        positions=dict(
            held_any_layer=sum(x["held_any"] for x in live),
            four_layer_same_start=sum(x["held"] for x in live),
            continuous=sum(x["continuous"] for x in live),
            staggered=sum(x["staggered"] for x in live),
            same_open_buys=sum(x["open_today"] for x in live),
            held_outside_b=sum(x["held"] and not x["on_b"] for x in live),
            held_without_comparison=sum(x["held"] and "direction" not in x for x in live),
            censored_occurrences=sum(len(x.get("censored", ())) for x in records),
        ),
        groups=[
            dict(year=y, quarter=q, industry=label, identity=identity, **_counts(v))
            for (y, q, label, identity), v in sorted(groups.items())
        ],
    )


def _prepare(h, menus, market, market_sha256):
    receipt = _projection(market, market_sha256)
    first = _starts(menus)
    if _hash(sorted(first)) != CODES:
        raise ValueError("original B/V company scope changed")
    timeline, records = _schedule(market.rows, h.days, h.days[-study.venue.SAMPLE])
    for e in records:
        start = first[e["symbol"]]
        e["before_first_list"] = None if not e["day"] else e["day"] < start
        e["before_procurement_year"] = e["year"] < start.year-(2 if start.month <= 4 else 1)
    return receipt, timeline, records


def coverage(h, menus, original, scope, market, *, market_sha256=None, progress=None):
    """Replay unchanged H under the existing market read lock. Never create a new decision."""
    with localcontext(Context(prec=28)):
        peer._check_scope(scope)
        days = h.days[-study.venue.SAMPLE:]
        live = peer._authenticated(original, h, days, menus)
        receipt, timeline, records = _prepare(h, menus, market, market_sha256)
        groups = _replay(h, menus, days, live[0], original, scope, timeline, progress)
        if live != peer._authenticated(original, h, days, menus):
            raise ValueError("quarterly study market changed during coverage")
        peer._check_scope(scope)
        _projection(market, receipt)
        return encoded(dict(
            version=VERSION, plan=PLAN, **peer.rights.policy.FLAGS, diagnostic_only=True,
            automatic_promotion=False, zero_return_screen=True, trading_authorized=False,
            source_sha256=peer.BODY, scope_sha256=peer.SCOPE, panel_sha256=peer.base.PANEL,
            calendar_sha256=digest(days), batches_sha256=scope["batches_sha256"],
            market_sha256=receipt, external_binding=market_sha256 is not None,
            rows_sha256=market.proof["rows_sha256"], layers=_LAYERS, cohort_count=len(groups),
            cohorts=groups, cohorts_sha256=digest(groups), interval=60, tariff="huaxin",
            costs=original["costs"], events=records, events_sha256=digest(records),
            summary=summarize(records),
        ))
