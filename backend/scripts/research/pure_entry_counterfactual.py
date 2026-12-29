"""One issuer, one fiscal year, one fresh seat. Enter now, wait for value or stay in cash."""

from collections import Counter, defaultdict
from decimal import Context, Decimal as D, localcontext
from statistics import median

from scripts.research import annual_peer_selection as peers

PLAN = "20261228-2006-pure-entry-counterfactual"
VERSION = "pure_entry_counterfactual_v1"
WAIT, HORIZON = 20, 60
MIN_EVENTS, MIN_MATCHES, MIN_YEARS, MIN_NAMES = 30, 15, 3, 10
ROUTES, CASES = peers.ROUTES, peers.SCENARIOS
base, study, digest, encoded = peers.base, peers.study, peers.digest, peers.encoded
CAPITAL, SEAT = peers.CAPITAL, peers.SEAT


def _clock(cfg):
    p = cfg["filing_provenance"]
    local = p["local_clock"]
    if (
        p["timing"] != "close_after_announcement" or local["strict"] is not True
        or local["documents"] != 0 or p["reconstructed"]["strict"] is not False
    ):
        raise ValueError("unmatched local clock or unreviewed new strict observations")
    return dict(local_documents=0, local_sha256=digest(local), timing=p["timing"])


def _source(ordinary, bank):
    from scripts.research import bank_stock_market, replay_pure_transition

    replay_pure_transition._screen(ordinary)
    _clock({"filing_provenance": bank})
    if (
        bank["version"] != bank_stock_market.filings.BANK_VERSION
        or bank["shortlist_scope_sha256"] != bank_stock_market.SCOPE
        or any(bank["industry_audit"][key] for key in (
            "mismatched", "unclassified", "overlapping_days",
        ))
        or bank["issues"].get("uncollected")
    ):
        raise ValueError("changed bank receipt scope or industry coverage")


def _queue(route, menu):
    queue, _, select = ROUTES[route]
    names = set(select(menu)[0])
    ranks = {
        pick.symbol: i for i, pick in enumerate(menu.close[queue], 1) if pick.symbol in names
    }
    if names != ranks.keys():
        raise ValueError("annual quality outside original shortlist")
    return ranks


def _valuation(w):
    return dict(yield_floor=str(w.conservative), median=str(w.peer_yield))


def _industry(label):
    if label is None:
        return None
    if not isinstance(label, str):
        raise ValueError("invalid daily industry label")
    label = label.strip()
    return None if label.casefold() in ("", study.venue.UNKNOWN, "未知") else label


def _check(event, first, menu, ranks, i, *, action=None, ledger_industry=None):
    """At one close, without seeing future fills, action days or report changes."""
    s = event["symbol"]
    info = dict(index=i, day=str(menu.day))
    if action is not None:
        return dict(info, status="action", kind=action.kind)
    age = i-event["index"]
    if not age:
        if _industry(ledger_industry) not in (None, first.industry):
            raise ValueError("arrival inconsistent with current industry")
        return None
    if not 1 <= age <= WAIT:
        raise ValueError("outside entry observation clock")
    if menu.day.year != event["year"]:
        return dict(info, status="year_boundary")
    report = menu.reports.get(s)
    if report is None:
        return dict(info, status="unavailable")
    if (
        report.year != event["fiscal_year"] or report.batch_id != event["batch_id"]
        or report.sha256 != event["sha256"] or report.day >= menu.day
        or str(report.day) != event["published"]
    ):
        return dict(info, status="changed_report")
    w = menu.close.watch.get(s)
    observed = _industry(ledger_industry)
    if w is not None and _industry(w.industry) not in (None, first.industry):
        return dict(info, status="changed_industry")
    # Industry history is independent of an individual listing's price or
    # watch coverage. Preserve the old representation for panel-visible vetoes.
    if observed is not None and observed != first.industry:
        return dict(info, status="changed_industry", ledger_change=dict(
            source="market.industry", day=str(menu.day), previous=first.industry, observed=observed,
        ))
    if w is not None:
        if w.annual_cash != first.annual_cash:
            return dict(info, status="changed_cash")
        if (
            s in ranks and _industry(w.industry) == first.industry
            and w.conservative is not None and w.peer_yield is not None
            and w.conservative > first.conservative
            and w.conservative-w.peer_yield > max(0, first.conservative-first.peer_yield)
        ):
            return dict(info, status="trigger", rank=ranks[s], **_valuation(w))
    if age == WAIT:
        return dict(info, status="expired")
    return None


def _support(events):
    return dict(
        count=len(events), names=len({e["symbol"] for e in events}),
        years=dict(Counter(str(e["year"]) for e in events)),
        dates=len({e["signal"] for e in events}),
        routes=dict(Counter(e["route"] for e in events)),
    )


def _enough(sample):
    return (
        sample["count"] >= MIN_MATCHES and sample["names"] >= MIN_NAMES
        and len(sample["years"]) >= MIN_YEARS
    )


def _schedule(days, sources):
    # Admission uses only this close. Inspect later closes separately, without
    # removing an earlier event if it won't lead to a trade or a complete window.
    seen, prior, events = set(), {}, []
    counts, admitted = defaultdict(Counter), defaultdict(list)
    for i, day in enumerate(days):
        for route, projection in sources.items():
            menu = projection[day]
            ranks = _queue(route, menu)
            admitted[route].append(ranks)
            for s, rank in ranks.items():
                counts[route]["quality_places"] += 1
                item, w = menu.reports[s], menu.close.watch.get(s)
                key = s, item.year
                if item.day >= day or item.level < 3 or item.symbol != s:
                    raise ValueError("future, unverified or ineligible entry report")
                if key in seen:
                    counts[route]["already_seen"] += 1
                    continue
                if not w or w.conservative is None or w.peer_yield is None:
                    counts[route]["no_valuation"] += 1
                    continue
                seen.add(key)
                if s in prior and i-prior[s] <= HORIZON:
                    counts[route]["overlap"] += 1
                    continue
                prior[s] = i
                end = days[i+HORIZON] if i+HORIZON < len(days) else None
                counts[route]["selected"] += 1
                counts[route]["tail"] += end is None
                events.append(dict(
                    index=i, signal=str(day), year=day.year, fiscal_year=item.year,
                    through=str(end) if end else None, route=route, industry=w.industry,
                    annual_cash=w.annual_cash, **_valuation(w), **peers._candidate(
                        menu, rank, menu.close[ROUTES[route][0]][rank-1],
                    ),
                ))
                events[-1]["published"] = str(item.day)
    for event in events:
        i, route = event["index"], event["route"]
        if event["through"] is None:
            event["upper"] = dict(status="right_censored")
            continue
        first = sources[route][days[i]].close.watch[event["symbol"]]
        for j in range(i+1, i+WAIT+1):
            trial = _check(event, first, sources[route][days[j]], admitted[route][j], j)
            if trial is not None:
                event["upper"] = trial
                break
    mature = [e for e in events if e["through"] is not None]
    upper = _support([e for e in mature if e["upper"]["status"] == "trigger"])
    return dict(
        counts=dict(counts), selected=len(events), mature=_support(mature),
        upper=upper, possible=len(mature) >= MIN_EVENTS and _enough(upper),
        exclusions=dict(Counter(e["upper"]["status"] for e in events)),
        events=events, events_sha256=digest(events),
    )


def schedule(menus, enriched, benriched, cfg, bcfg):
    """Only an upper bound. Dated issuer actions and market labels can still veto it."""
    _source(cfg["filing_provenance"], bcfg["filing_provenance"])
    proofs = peers._verify(menus, enriched, benriched, cfg, bcfg)
    reports = dict(ordinary=enriched, bank=benriched)
    selection = _schedule(list(menus), reports)
    return encoded(dict(
        version=VERSION, plan=PLAN, **peers.FLAGS, sources=proofs,
        clocks=dict(ordinary=_clock(cfg), bank=_clock(bcfg)), wait=WAIT, horizon=HORIZON,
        **selection,
    ))


def _orders(event, menu, rank, funds):
    queue, name, _ = ROUTES[event["route"]]
    pick = menu.close[queue][rank-1]
    if (
        pick.source != queue or pick.industry != event["industry"]
        or pick.symbol != event["symbol"]
    ):
        raise ValueError("different same-issuer purchase")
    books = {}
    for key, flags in CASES.items():
        book = base.Book(study.ledger.Setup(name, HORIZON, 0, *flags), funds)
        if (
            book.active.queue != queue or not book.active.daily or book.active.sell != "hold"
            or book.cash != CAPITAL or book.tariffs != base.orders.HUAXIN
        ):
            raise ValueError("changed personal one-seat account")
        books[key] = book, pick
    return books


def _leg(books, key, days, reason):
    if not books:
        return dict(
            sent=False, filled=False, outcome=reason, held_closes=0, turnover=D(), drawdown=D(),
            net=CAPITAL, pnl=D(), friction=D(), dividends=D(), tax=D(), pending_tax=D(),
        )
    book, pick = books[key]
    row = peers._leg(book, pick, days)
    if "blocked" not in row:
        peak, drawdown = CAPITAL, D()
        for v in book.equity:
            peak = max(peak, v)
            drawdown = min(drawdown, (v-peak)/peak)
        # A delayed account held cash before the trigger. Count its entire common horizon.
        row.update(turnover=book.traded/CAPITAL, drawdown=drawdown)
    return row


class _Trial:
    def __init__(self, event, menu, funds):
        self.event, self.funds = event, funds
        self.first = menu.close.watch[event["symbol"]]
        self.now = _orders(event, menu, event["rank"], funds)
        self.wait, self.decision = {}, None
        self.actions = []
        self._industry_proof = None

    def required(self):
        symbols = {self.event["symbol"]} if self.decision is None else set()
        for books in (self.now, self.wait):
            for book, _ in books.values():
                symbols.update(book.required())
        return symbols

    def step(self, market, menu, ranks, i):
        if market.day != menu.day:
            raise ValueError("unmatched auction and annual clock")
        s = self.event["symbol"]
        today = market.inputs.events.get(market.day, {})
        action = today.get(s)
        if s in today:
            if action is None:
                raise ValueError("unknown issuer action")
            self.actions.append((market.day, action.kind))
        if self.decision is None:
            self.decision = _check(
                self.event, self.first, menu, ranks, i, action=action,
                ledger_industry=market.industry(s),
            )
            if self.decision and "ledger_change" in self.decision:
                self._industry_proof = digest(self.decision)
            if self.decision and self.decision["status"] == "trigger":
                self.wait = _orders(self.event, menu, self.decision["rank"], self.funds)
        peers._step(self.now, market)
        peers._step(self.wait, market)

    def result(self, days):
        start = self.event["index"]
        end = start+HORIZON+1
        decision = self.decision
        veto = self._industry_proof is not None
        if (
            end > len(days) or str(days[end-1]) != self.event["through"] or not decision
            or veto and (
                digest(decision) != self._industry_proof
                or not start < decision["index"] <= self.event["upper"]["index"]
                or decision["day"] != str(days[decision["index"]])
            )
            or not veto and decision["status"] != "action" and decision != self.event["upper"]
        ):
            raise ValueError("changed waiting rule or horizon")
        results = {}
        for key in CASES:
            a = _leg(self.now, key, days[start:end], "now")
            b = _leg(self.wait, key, days[decision["index"]:end], decision["status"])
            pair = dict(now=a, wait=b)
            if "blocked" not in a and "blocked" not in b:
                pair.update(
                    direct=(b["net"]-a["net"])/SEAT, now_cash=a["pnl"]/SEAT,
                    wait_cash=b["pnl"]/SEAT, drawdown=b["drawdown"]-a["drawdown"],
                    fee_delta=b["friction"]-a["friction"],
                    turnover_delta=b["turnover"]-a["turnover"],
                    days_less=a["held_closes"]-b["held_closes"],
                    dividend_delta=D(b["dividends"])-D(a["dividends"]),
                    missed_dividends=D() if b["filled"] else D(a["dividends"]),
                )
                if a["filled"] and b["filled"]:
                    if any(d <= b["day"] for d, _ in self.actions):
                        raise ValueError("both acquired through an intervening corporate action")
                    pair.update(
                        per_principal=b["pnl"]/b["principal"]-a["pnl"]/a["principal"],
                        unit_saving=(a["principal"]+a["friction"])/a["quantity"]
                        - (b["principal"]+b["friction"])/b["quantity"],
                    )
            results[key] = pair
        return dict(decision=decision, actions=self.actions, scenarios=results)


def _replay(h, menus, sources, events, issuer, progress):
    days = list(menus)
    entering, active, records = defaultdict(list), {}, {}
    for j, event in enumerate(events):
        if event["through"]:
            entering[event["index"]].append(j)
    if not entering:
        return records, []
    batches, i = [], 0

    def required():
        return set().union(*(trial.required() for trial in active.values()))

    for batch in study.venue.batches(
        h, required, start=days[0], distribution=issuer, extra_stocks=menus,
    ):
        batches.append(batch.proof)
        for day in batch.days:
            if i >= len(days) or days[i] != day:
                raise ValueError("changed entry market calendar")
            market = batch.day(day)
            study._eligible(market, menus[day])
            allowed = {k: _queue(k, v[day]) for k, v in sources.items()}
            for j in entering.get(i, ()):
                event = events[j]
                active[j] = _Trial(event, menus[day], h.funds)
            for j, trial in list(active.items()):
                route = trial.event["route"]
                trial.step(market, sources[route][day], allowed[route], i)
                if i == trial.event["index"]+HORIZON:
                    records[j] = trial.result(days)
                    del active[j]
            i += 1
        if progress:
            progress(i, batch.days[-1], len(records))
    if active or i != len(days) or len(records) != sum(map(len, entering.values())):
        raise ValueError("incomplete entry market replay")
    return records, batches


def _populations(plan, records):
    events = plan["events"]
    expected = {i for i, event in enumerate(events) if event["through"]}
    if records.keys() != expected:
        raise ValueError("missing entry attempt or unexpected censored result")
    complete, blocked, reasons = Counter(), Counter(), Counter()
    attempts = {k: Counter() for k in CASES}
    common, both, triggers = [], [], []
    for j in sorted(records):
        event, r = events[j], records[j]
        status, paths = r["decision"]["status"], r["scenarios"]
        if paths.keys() != CASES.keys():
            raise ValueError("missing cost or settlement for entry")
        reasons[status] += 1
        if status == "trigger":
            triggers.append(event)
        for k, path in paths.items():
            for side in ("now", "wait"):
                leg = path[side]
                outcome = "filled" if leg["filled"] else leg["outcome"]
                attempts[k][side+"/"+outcome] += 1
                if "blocked" in leg:
                    blocked[k+"/"+side+"/"+leg["blocked"]] += 1
        for settle in ("strict", "supplemental"):
            complete[settle] += all(
                "direct" in v for k, v in paths.items() if k.startswith(settle+"_")
            )
        if all("direct" in path for path in paths.values()):
            common.append((event, r))
            if all("per_principal" in path for path in paths.values()):
                both.append((event, r))
    coverage = dict(
        planned=len(events), mature=len(records), tail=len(events)-len(records),
        triggers=_support(triggers), decisions=dict(reasons), executions=attempts,
        completed_by_settlement=dict(complete), interrupted_legs=dict(blocked),
        common=_support([e for e, _ in common]), double_fills=_support([e for e, _ in both]),
    )
    return coverage, common, both


def _metric(observations):
    days, years = defaultdict(list), defaultdict(list)
    for event, value in observations:
        days[event["signal"]].append(value)
    for stamp, sample in days.items():
        years[stamp[:4]].append(peers._mean(sample))
    annual = {k: peers._mean(v) for k, v in years.items()}
    values = [v for _, v in observations]
    return dict(
        n=len(values), mean=peers._mean(annual.values()), median=median(values), yearly=annual,
        positive=sum(v > 0 for v in values), negative=sum(v < 0 for v in values),
        equal=sum(v == 0 for v in values),
        leave_year={k: peers._mean([v for y, v in annual.items() if y != k]) for k in annual},
    )


def _metrics(key, common, both):
    totals = {
        field: _metric([(e, r["scenarios"][key][field]) for e, r in common])
        for field in (
            "direct", "wait_cash", "now_cash", "drawdown", "days_less",
            "turnover_delta", "fee_delta", "dividend_delta", "missed_dividends",
        )
    }
    for field in ("per_principal", "unit_saving"):
        totals[field] = _metric([(e, r["scenarios"][key][field]) for e, r in both])
    # Zero outside a category preserves the exact day and year weights of the total.
    groups = {k: [] for k in ("no_signal", "not_both_filled", "both_filled")}
    size = Counter()
    for e, r in common:
        path = r["scenarios"][key]
        category = "both_filled" if "per_principal" in path else "not_both_filled"
        if r["decision"]["status"] != "trigger":
            category = "no_signal"
        size[category] += 1
        for k, observations in groups.items():
            observations.append((e, path["direct"] if k == category else D()))
    totals["attribution"] = {
        k: dict(n=size[k], contribution=_metric(v)["mean"]) for k, v in groups.items()
    }
    return totals


def _summary(plan, records):
    coverage, common, both = _populations(plan, records)
    failed = []
    if coverage["mature"] < MIN_EVENTS:
        failed.append("mature")
    for k in ("triggers", "double_fills"):
        if not _enough(coverage[k]):
            failed.append(k)
    if failed:
        return dict(status="insufficient_evidence", failed=failed, coverage=coverage)
    metrics = {k: _metrics(k, common, both) for k in CASES}
    if any(
        m[k]["mean"] <= 0 for m in metrics.values()
        for k in ("direct", "wait_cash", "per_principal", "unit_saving")
    ):
        status = "no_joint_benefit"
    elif any(v <= 0 for m in metrics.values() for v in m["direct"]["leave_year"].values()):
        status = "unstable_increment"
    else:
        status = "positive_historical_timing_diagnostic_only"
    return dict(status=status, coverage=coverage, scenarios=metrics)


def _evidence(records, summary):
    # On inadequate support only release the execution proof, never a return comparison.
    output = []
    for j, record in sorted(records.items()):
        if summary["status"] == "insufficient_evidence":
            proof = {}
            for case, paths in record["scenarios"].items():
                proof[case] = {
                    side: {k: v for k, v in paths[side].items() if k in (
                        "sent", "filled", "quantity", "day", "outcome", "blocked",
                        "held_closes", "completed_closes", "order_sha256", "fills_sha256",
                    )} for side in ("now", "wait")
                }
            record = dict(record, scenarios=proof)
        output.append(dict(event_index=j, **record))
    return output


def _market(h, menus):
    days = list(menus)
    tariffs = [t.contract() for t in base.orders.HUAXIN]
    if (
        h.days[-len(days):] != days or digest(h.proof) != base.report.panel.INPUT_SHA
        or h.funds.sha256 != h.proof["funds"]
        or digest(peers.rights._panel(days, h, menus)) != base.PANEL
        or base.report.paired._digest(tariffs) != base.report.paired.PERSONAL_FEES
        or CAPITAL*base.orders.SEAT != SEAT
    ):
        raise ValueError("unverified entry market or personal rate")
    return tariffs


def diagnose(h, menus, enriched, benriched, cfg, bcfg, *, progress=None):
    """Run the three entry alternatives. Idle cash always remains at the initial capital."""
    study.verify_plan()
    args = menus, enriched, benriched, cfg, bcfg
    plan = schedule(*args)
    h.verify_derived()
    tariffs = _market(h, menus)
    issuer = None
    if plan["mature"]["count"]:
        issuer = study.distribution.load_distribution()
        if issuer.sha256 != study.PRICE_PROOF:
            raise ValueError("changed entry action witness")
    sources = dict(ordinary=enriched, bank=benriched)
    with localcontext(Context(prec=28)):
        records, batches = _replay(h, menus, sources, plan["events"], issuer, progress)
        summary = _summary(plan, records)
        evidence = _evidence(records, summary)
    h.verify()
    if (
        (issuer is not None and issuer != study.distribution.load_distribution())
        or _market(h, menus) != tariffs or schedule(*args) != plan
    ):
        raise ValueError("changed entry action, price or report inputs")
    return encoded(dict(
        **plan, summary=summary, records=evidence, records_sha256=digest(evidence),
        capital=CAPITAL, seat=SEAT, idle_cash=CAPITAL, tariffs=tariffs, batches=batches,
        market_sha256=digest(h.proof), issuer_sha256=issuer.sha256 if issuer else None,
        book_version=study.ledger.VERSION, fill_version=base.orders.VERSION,
    ))
