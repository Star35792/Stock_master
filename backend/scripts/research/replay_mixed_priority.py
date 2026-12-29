"""Run the predeclared retained-ETF order comparison in one cash ledger per account."""

import json
from collections import Counter
from decimal import ROUND_HALF_EVEN, localcontext

from scripts.research import (
    replay_mixed_breadth as breadth,
    replay_mixed_breadth_rights as origin,
)

PLAN = "401f377"
VERSION = "mixed_stocks_before_funds_v1"
CONTROLS = ("old", "inc_stocks", "core_combo", "inc_breadth", "inc_combo")
PARENTS = dict(first_core="core_combo", first_breadth="inc_breadth", first_combo="inc_combo")
NAMES = CONTROLS+tuple(PARENTS)
second = breadth.second
study = second.study
orders = second.orders
FUNDS = breadth.funds.INDUSTRIES


def queues(rows, ids, panel, extra):
    groups = breadth.queues(rows, ids, panel, extra)
    return {n: groups[PARENTS.get(n, n)] for n in NAMES}


def retained(picks, holdings):
    """Preserve the original relative order within each asset type, including tail picks."""
    if any((p.symbol in FUNDS) != (p.source == "fund") for p in picks):
        raise ValueError("unverified equity or ETF pick")
    reference = second.ranks.prioritize("blend", picks, holdings)
    return reference, tuple(sorted(reference, key=lambda p: p.symbol in FUNDS))


def _orders(pending):
    return {v.symbol: v for v in pending}


def _stock_targets(plan):
    return {s: t for s, t in plan.items() if s not in FUNDS}


class Book(second.Book):
    """At this same pre-reservation close, independently project both first batches."""

    def decision(self, market, candidates, equity):
        cfg = self.setup
        if cfg.name not in PARENTS:
            return super().decision(market, candidates, equity)
        elapsed = len(self.days)-1-cfg.offset
        if elapsed < 0 or elapsed % cfg.interval:
            return None
        choice = candidates[cfg.name]
        if choice != candidates[PARENTS[cfg.name]]:
            raise ValueError("changed ranking or seat budget")
        previous, ordered = retained(choice.picks, self.holdings)

        def targets(queue, audit):
            return orders.targets(
                market, "immediate", queue, self.holdings, equity, cfg.stress, audit,
                multipliers=choice.multipliers,
            )

        def project(plan):
            return orders.freeze(
                market, plan, self.holdings, self.prices, equity, self.cash, cfg.stress, Counter(),
            )

        before, after = targets(previous, Counter()), targets(ordered, self.audit)
        shadow, self._expected = project(before), project(after)
        ref, live = _stock_targets(before), _stock_targets(after)
        ref_orders, live_orders = _orders(shadow), _orders(self._expected)
        if previous == ordered and (before != after or shadow != self._expected):
            raise ValueError("unexplained stock priority change")
        self.audit["priority_reordered"] += previous != ordered
        self.audit["targets_changed"] += before != after
        self.audit["stock_targets_changed"] += ref != live
        self.audit["stock_seats_added"] += max(0, len(live)-len(ref))
        self.audit["stock_seats_lost"] += max(0, len(ref)-len(live))
        self.audit["more_stock_days"] += len(live) > len(ref)
        self.audit["projected_orders_changed"] += ref_orders != live_orders
        self.audit["projected_stock_orders_changed"] += (
            _stock_targets(ref_orders) != _stock_targets(live_orders)
        )
        for name, pending in (("prior", shadow), ("priority", self._expected)):
            self.audit[name+"_stock_buys"] += sum(
                x.quantity > 0 and x.symbol not in FUNDS for x in pending
            )
        return after

    def _schedule(self, market, decision, equity, blocked, retry, cash, **options):
        super()._schedule(market, decision, equity, blocked, retry, cash, **options)
        if decision is not None and self.setup.name in PARENTS:
            if self.pending != self._expected:
                raise ValueError("projected and actual first reservations differ")
            self._expected = None


def verify(result, previous):
    for field in ("data", "issuer", "capital", "fill_version", "book_version", "costs",
                  "metrics", "pairs_version", "intervals", "offsets", "batches"):
        if field == "batches":
            # Open inventories affect each batch's union of symbols. Compare exact inputs
            # where that union is the same and never require different holdings to match.
            for a, b in zip(result[field], previous[field], strict=True):
                if (
                    any(str(a[k]) != str(b[k]) for k in ("start", "end", "sessions"))
                    or a["stock_universe"] == b["stock_universe"] and second._normalized(a) != b
                ):
                    raise ValueError("changed priority batch evidence")
        elif second._normalized(result[field]) != previous[field]:
            raise ValueError(f"priority comparison inputs changed: {field}")
    windows = [result["continuous"], *result["windows"]]
    prior = [previous["continuous"], *previous["windows"]]
    if len(windows) != 7:
        raise ValueError("missing priority window")
    for now, saved in zip(windows, prior, strict=True):
        if now["calendar_sha256"] != saved["calendar_sha256"]:
            raise ValueError("changed priority dates")
        for name in CONTROLS:
            rows = second._arm(now, name)
            if len(rows) != 160 or second._normalized(rows) != second._arm(saved, name):
                raise ValueError(f"non-reproducible priority control: {name}")


def _run(h, selected, panel, *, progress=None):
    previous = origin.source()
    if previous["plan"] != breadth.PLAN or previous["version"] != breadth.VERSION:
        raise ValueError("unverified reference account")
    breadth.trial._verify_shortlists(h, selected, panel)
    if breadth.trial.stock.digest(panel) != breadth.PANEL:
        raise ValueError("stock panel differs from the control")
    with localcontext(prec=28, rounding=ROUND_HALF_EVEN):
        result = study.replay(
            h, names=NAMES, queues=queues, book_class=Book,
            extra_stocks=selected, progress=progress,
            proof=dict(
                version=VERSION, plan=PLAN, primary="first_combo", baseline="inc_combo",
                interval=60, control=origin.BODY, panel_sha256=breadth.PANEL,
                counts_sha256=previous["rules"]["counts_sha256"], parents=PARENTS.copy(),
            ),
        )
    verify(result, previous)
    breadth.trial._verify_shortlists(h, selected, panel)
    if breadth.trial.stock.digest(panel) != breadth.PANEL:
        raise ValueError("changed stock evidence during replay")
    result.update(
        version=VERSION, plan=PLAN, original_plan=study.PLAN, automatic_promotion=False,
        scale_witness=second.scale_audit.HASH,
    )
    return result


def run(h=None, *, progress=None, panel_progress=None):
    h = h or study.venue.history(study.load_market())
    return _run(h, *breadth.trial.stock.build(h, progress=panel_progress), progress=progress)


if __name__ == "__main__":
    print(json.dumps(run(), ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str))
