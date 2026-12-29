"""Isolated non-subscription replay for the seven share queues and their two controls."""

import json
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict
from decimal import ROUND_HALF_EVEN, localcontext
from types import MappingProxyType

from scripts.ingest import collect_mixed_rights as extra
from scripts.research import (
    replay_mixed_breadth as breadth,
    replay_mixed_breadth_rights as prior,
    replay_mixed_declined_rights as replay,
    replay_mixed_followups as trial,
)

VERSION = "mixed_selection_declined_rights_v1"
SETTLEMENT = "mixed_six_strict_non_subscription_v1"
NAMES = (*trial.ANCHORS, *trial.ARMS)
ACTIONS = MappingProxyType({**replay.issuer.ACTIONS, **extra.ACTIONS})
EXPECTED = {
    (0, "601555.SH"): 8, (0, "600030.SH"): 139, (0, "000970.SZ"): 4,
    (0, "601108.SH"): 10, (0, "601916.SH"): 13, (1, "601555.SH"): 8,
    (2, "600030.SH"): 16, (2, "601108.SH"): 12, (3, "601916.SH"): 34,
}
TARGETS = "0941336723468f1338a25bf7018af9e8685d98bc8e5a2cf93eca83e43ea7373a"


class Ledger(replay.rights.Ledger):
    """Extend the private date index only. Keep the original six receipts mandatory."""

    def __init__(self, proofs):
        if not isinstance(proofs, Mapping) or len(ACTIONS) != 6 or proofs.keys() != ACTIONS.keys():
            raise ValueError("expected exactly six reviewed issues")
        super().__init__({k: proofs[k] for k in replay.issuer.ACTIONS})
        for key in extra.ACTIONS:
            p = proofs[key]
            extra.validate(p)
            if key != (p.symbol, p.ex_date) or p.action != ACTIONS[key]:
                raise ValueError("misidentified follow-up issue")
        receipts = [r for p in proofs.values() for r in p.receipts]
        if (
            len({r.batch_id for r in receipts}) != 12
            or len({r.snapshot_id for r in receipts}) != 12
        ):
            raise ValueError("shared receipts across rights archives")
        previous = None
        for p in sorted(proofs.values(), key=lambda x: x.record_date):
            span = (p.record_date, *p.suspended_days, p.ex_date)
            if (
                len(span) != 8 or tuple(sorted(set(span))) != span
                or p.disclosed >= p.record_date or previous is not None and previous >= p.disclosed
            ):
                raise ValueError("overlapping or unordered rights evidence")
            previous = p.ex_date
            self._records[p.record_date] = self._ex[p.ex_date] = p

    def summary(self):
        summary = super().summary()
        if self._verified:
            summary["version"] = SETTLEMENT
        return summary


def _load(days):
    base, additions = replay.issuer.load_rights(), extra.load_rights()
    if base.keys() != replay.issuer.ACTIONS.keys() or additions.keys() != extra.ACTIONS.keys():
        raise ValueError("unexpected rights archive membership")
    proofs = {**base, **additions}
    Ledger(proofs)
    for p in proofs.values():
        i = days.index(p.record_date)
        if (
            tuple(days[i:i+8]) != (p.record_date, *p.suspended_days, p.ex_date)
            or i//replay.first.BLOCK != (i+7)//replay.first.BLOCK
        ):
            raise ValueError("rights span missing or crossing a reset")
    return proofs


def _check(original, h, selected, panel, distribution):
    first = replay.first
    first.verify_plan()
    h.verify()
    trial._verify_shortlists(h, selected, panel)
    expected = dict(
        version=trial.FACTORS, plan=trial.PLAN, names=NAMES, data=h.proof,
        control_plan=trial.second.PLAN, original_plan=first.PLAN,
        scale_witness=trial.second.scale_audit.HASH, issuer=asdict(distribution),
        fill_version=first.orders.VERSION, book_version=first.ledger.VERSION,
        metrics=first.ledger.metrics.VERSION, pairs_version=first.pairs.VERSION,
        intervals=first.pairs.INTERVALS, offsets=first.pairs.OFFSETS, capital=first.ledger.INITIAL,
        costs=[m.contract() for m in first.orders.TARIFFS],
        rules=dict(
            plan=trial.PLAN, selected=trial.stock.VERSION, panel=panel,
            panel_sha256=trial.stock.digest(panel), control=trial.BODY, primary="rev", interval=60,
        ),
    )
    if (
        distribution.sha256 != first.PRICE_PROOF or h.proof["funds"] != h.funds.sha256
        or prior._canonical(original) != breadth.BODY
        or expected["rules"]["panel_sha256"] != breadth.PANEL
        or replay.digest(expected) != replay.digest({k: original[k] for k in expected})
    ):
        raise ValueError("changed selection archive, rules or evidence")
    return replay.digest(expected)


def _tally(rows):
    failed = [r for r in rows if "blocked" in r["outcome"]]
    counts = Counter(v["symbol"] for r in rows for v in r["verified_declines"])
    return dict(
        affected=len(rows), completed=len(rows)-len(failed), changed_blocked=len(failed),
        verified_declines=sum(counts.values()), declines_by_symbol=dict(sorted(counts.items())),
        blocked_reasons=dict(Counter(r["outcome"]["blocked"] for r in failed)),
    )


def _run(h, selected, panel, *, progress=None):
    original = breadth.third_control()
    with localcontext(prec=28, rounding=ROUND_HALF_EVEN):
        distribution = replay.first.distribution.load_distribution()
        contract = _check(original, h, selected, panel, distribution)
        days = h.days[-replay.venue.SAMPLE:]
        groups = replay._targets(original, days, names=NAMES, expected=EXPECTED, actions=ACTIONS)
        proofs = _load(days)
        rows, batches = replay._replay(
            h, groups, distribution, proofs, original["batches"], progress, names=NAMES,
            book_class=trial.second.Book, extra_stocks=selected, queues=trial.queues,
            ledger_class=Ledger,
        )
        targets = [dict(window=r["window"], original=r["original"]) for r in rows]
        if (
            len(rows) != sum(EXPECTED.values()) or replay.digest(targets) != TARGETS
            or _load(days) != proofs
            or _check(original, h, selected, panel, replay.first.distribution.load_distribution())
            != contract
        ):
            raise ValueError("incomplete paths or changed selection evidence")
    return dict(
        version=VERSION, settlement=SETTLEMENT, plan=trial.PLAN, source_sha256=breadth.BODY,
        research_only=True, ex_post=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, automatic_promotion=False, targets_sha256=TARGETS,
        contract_sha256=contract, rights=[asdict(proofs[k]) for k in sorted(proofs)],
        batches=batches, batches_sha256=replay.digest(batches),
        prior_batches_sha256=replay.digest(original["batches"]),
        controls=_tally([r for r in rows if r["original"]["name"] in trial.ANCHORS]),
        arms=_tally([r for r in rows if r["original"]["name"] in trial.ARMS]),
        **_tally(rows), rows_sha256=replay.digest(rows), rows=rows,
    )


def run(h=None, *, progress=None, panel_progress=None):
    h = h or replay.venue.history(replay.first.load_market())
    return _run(h, *trial.stock.build(h, progress=panel_progress), progress=progress)


if __name__ == "__main__":
    print(json.dumps(run(), ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str))
