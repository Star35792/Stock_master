"""Recover verified non-subscriptions only. Keep the original breadth experiment intact."""

import gzip
import json
from dataclasses import asdict
from decimal import ROUND_HALF_EVEN, localcontext
from hashlib import sha256
from pathlib import Path

from scripts.research import (
    replay_mixed_breadth as breadth,
    replay_mixed_declined_rights as replay,
)

VERSION = "mixed_breadth_declined_rights_v1"
PLAN = "297df6e"
ORIGINAL = "20261228-1409-mixed-breadth.json.gz"
PACKED = "bf122b24b0bb436eb6f762d0899aa0c9b17494b36f592a4f231b37339899c757"
BODY = "12a86a09d0a22c5c4fe439ef1739b1983995e8c849153387167e921b11bce380"
EXPECTED = {
    (0, "600030.SH"): 291, (0, "601916.SH"): 2,
    (2, "600030.SH"): 40, (3, "601916.SH"): 26,
}


def source():
    blob = (Path("data/backtests")/ORIGINAL).read_bytes()
    if sha256(blob).hexdigest() != PACKED:
        raise ValueError("incorrect original breadth archive")
    raw = gzip.decompress(blob)
    if sha256(raw).hexdigest() != BODY:
        raise ValueError("incorrect original breadth contents")
    return json.loads(raw)


def _canonical(result):
    return sha256(json.dumps(
        result, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
    ).encode()).hexdigest()


def _check(result, h, selected, panel, distribution):
    first = replay.first
    first.verify_plan()
    h.verify()
    breadth.trial._verify_shortlists(h, selected, panel)
    days = h.days[-replay.venue.SAMPLE:]
    width = [(d, *breadth.counts(h.panel[d])) for d in days]
    expected = dict(
        version=breadth.VERSION, plan=breadth.PLAN, names=breadth.NAMES,
        data=h.proof, issuer=asdict(distribution), fill_version=first.orders.VERSION,
        book_version=first.ledger.VERSION, metrics=first.ledger.metrics.VERSION,
        pairs_version=first.pairs.VERSION, intervals=first.pairs.INTERVALS,
        offsets=first.pairs.OFFSETS, capital=first.ledger.INITIAL,
        costs=[m.contract() for m in first.orders.TARIFFS],
        rules=dict(
            version=breadth.VERSION, plan=breadth.PLAN, primary="inc_combo", interval=60,
            original=breadth.trial.BODY, factors=breadth.BODY,
            panel_sha256=breadth.trial.stock.digest(panel), budget=breadth.second.DAILY,
            daily_counts=width, counts_sha256=breadth.trial.stock.digest(width),
        ),
    )
    if (
        distribution.sha256 != first.PRICE_PROOF or h.proof["funds"] != h.funds.sha256
        or _canonical(result) != BODY or expected["rules"]["panel_sha256"] != breadth.PANEL
        or replay.digest(expected) != replay.digest({k: result[k] for k in expected})
    ):
        raise ValueError("changed breadth settings or original evidence")
    return replay.digest(expected)


def _run(h, selected, panel, *, progress=None):
    original = source()
    with localcontext(prec=28, rounding=ROUND_HALF_EVEN):
        distribution = replay.first.distribution.load_distribution()
        contract = _check(original, h, selected, panel, distribution)
        days = h.days[-replay.venue.SAMPLE:]
        groups = replay._targets(original, days, names=breadth.NAMES, expected=EXPECTED)
        proofs = replay.issuer.load_rights()
        rows, batches = replay._replay(
            h, groups, distribution, proofs, original["batches"], progress,
            names=breadth.NAMES, book_class=breadth.second.Book,
            extra_stocks=selected, queues=breadth.queues,
        )
        if (
            proofs != replay.issuer.load_rights() or len(rows) != sum(EXPECTED.values())
            or _check(original, h, selected, panel, replay.first.distribution.load_distribution())
            != contract
        ):
            raise ValueError("incomplete or changed breadth rights paths")
    failed = sum("blocked" in row["outcome"] for row in rows)
    return dict(
        version=VERSION, settlement=replay.rights.VERSION, plan=PLAN, source_sha256=BODY,
        research_only=True, ex_post=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, automatic_promotion=False,
        contract_sha256=contract, rights=[asdict(proofs[k]) for k in sorted(proofs)],
        batches=batches, batches_sha256=replay.digest(batches),
        prior_batches_sha256=replay.digest(original["batches"]), affected=len(rows),
        completed=len(rows)-failed, changed_blocked=failed,
        rows_sha256=replay.digest(rows), rows=rows,
    )


def run(h=None, *, progress=None, panel_progress=None):
    h = h or replay.venue.history(replay.first.load_market())
    return _run(h, *breadth.trial.stock.build(h, progress=panel_progress), progress=progress)


if __name__ == "__main__":
    print(json.dumps(run(), ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str))
