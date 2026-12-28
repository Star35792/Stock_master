"""Second, post-diagnostic experiment. Keep the first fill, tax and action model intact."""

import gzip
import json
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal as D, localcontext
from hashlib import sha256
from pathlib import Path

from scripts.research import (
    audit_mixed_quote_scale as scale_audit,
    mixed_candidate_queue as ranks,
    mixed_cash_account as ledger,
    mixed_cash_orders as orders,
    replay_mixed_accounts as study,
)

VERSION = "mixed_sources_and_review_v1"
PLAN = "c2343b7"
REFERENCE = "20261228-1303-mixed-main-board-industry.json.gz"
PACKED = "265d34578cbca97445d6f32edf6210883ae99bc4f078acb5da5a4e043604c732"
BODY = "dd9b7eb2dac57fb39259bcbfa06ac078a6d1960939c7b3e1e3b092905b564ba6"
NAMES = (
    "old", "blend", "rank_only", "trim", "swap", "core", "risk_core",
    "fast_review", "core_review",
)
REVIEW = {"fast_review": "blend", "core_review": "core"}
DAILY = D(".01")


@dataclass(frozen=True, slots=True)
class Choices:
    picks: tuple[ranks.Pick, ...]
    multipliers: dict[str, D] | None = None


def interleave(groups):
    """One rank per positive, same-source opportunity. The best occurrence wins."""
    keys = []
    for name in ranks.SOURCES:
        passed = (p for p in groups[name] if p.z is not None and p.z > 0)
        keys.extend((i, p.z.copy_negate(), p.symbol, p) for i, p in enumerate(passed))
    best = {}
    for _, _, symbol, pick in sorted(keys, key=lambda row: row[:3]):
        best.setdefault(symbol, pick)
    return tuple(best.values())


def queues(rows, ids, funds):
    groups = ranks.queues(rows, ids, funds)
    core = groups["old"] + groups["fund"]
    scale = {}
    for symbol, item in funds.items():
        v = getattr(item, "volatility", None)
        if not isinstance(v, D) or not v.is_finite() or v <= 0:
            raise ValueError("invalid volatility on the validated ETF panel")
        if item.momentum > 0:
            scale[symbol] = min(D(1), DAILY/v)
    original, combined = Choices(groups["blend"]), Choices(core)
    return dict(
        old=Choices(groups["old"]), blend=original, rank_only=Choices(interleave(groups)),
        trim=Choices(ranks.blend(groups, sources=("low", "fund"))),
        swap=Choices(ranks.blend(groups, sources=("old", "fund"))),
        core=combined, risk_core=Choices(core, scale), fast_review=original, core_review=combined,
    )


class Book(ledger.Book):
    """Full decisions keep the original 16-name retention. Interim reviews only sell."""

    def decision(self, market, candidates, equity):
        cfg = self.setup
        elapsed = len(self.days)-1-cfg.offset
        if elapsed < 0:
            return None
        if elapsed % cfg.interval == 0:
            picked = candidates[cfg.name]
            return orders.targets(
                market, "blend", picked.picks, self.holdings, equity, cfg.stress, self.audit,
                multipliers=picked.multipliers,
            )
        if cfg.name not in REVIEW or elapsed % 20:
            return None
        eligible = {p.symbol for p in candidates[cfg.name].picks}
        plan = {s: orders.Target(n, orders.SEAT) for s, n in self.holdings.items()
                if s in eligible}
        self.audit["reviews"] += 1
        self.audit["review_exit_targets"] += len(self.holdings)-len(plan)
        return plan


def reference():
    blob = (Path("data/backtests")/REFERENCE).read_bytes()
    if sha256(blob).hexdigest() != PACKED:
        raise ValueError("changed first-run archive")
    raw = gzip.decompress(blob)
    if sha256(raw).hexdigest() != BODY:
        raise ValueError("changed first-run content")
    return scale_audit.reconcile(json.loads(raw), scale_audit.witness())


def _arm(window, name, interval=None):
    return [{k: v for k, v in row.items() if k != "name"} for row in window["accounts"]
            if row["name"] == name and interval in (None, row["interval"])]


def _normalized(value):
    return json.loads(json.dumps(value, default=str, allow_nan=False))


def verify(result, source):
    """An independently archived amount, fill, stop or curve must never change."""
    for field in ("data", "issuer", "capital", "fill_version", "book_version", "costs",
                  "metrics", "pairs_version", "intervals", "offsets"):
        if _normalized(result[field]) != source[field]:
            raise ValueError(f"changed comparison inputs: {field}")
    current = [result["continuous"], *result["windows"]]
    previous = [source["continuous"], *source["windows"]]
    if len(current) != 7:
        raise ValueError("incomplete second study")
    for w, ref in zip(current, previous, strict=True):
        if w["calendar_sha256"] != ref["calendar_sha256"]:
            raise ValueError("changed comparison calendar")
        for name in ("old", "blend"):
            rows = _arm(w, name)
            if len(rows) != 160 or _normalized(rows) != _arm(ref, name):
                raise ValueError(f"non-reproducible control: {name}")
        for name, base in REVIEW.items():
            rows = _arm(w, name, 20)
            if len(rows) != 80 or rows != _arm(w, base, 20):
                raise ValueError("a regular decision was confused with an interim review")
        for row in w["accounts"]:
            if row["name"] in REVIEW and row["interval"] == 60 and "blocked" not in row:
                due = len(range(row["offset"], w["sessions"], 20))-row["audit"]["decisions"]
                if row["audit"].get("reviews", 0) != due:
                    raise ValueError("missing interim reviews")


def run(h=None, *, progress=None):
    source = reference()
    h = h or study.venue.history(study.load_market())
    with localcontext(prec=28, rounding=ROUND_HALF_EVEN):
        result = study.replay(
            h, names=NAMES, queues=queues, book_class=Book, progress=progress,
            proof=dict(
                version=VERSION, plan=PLAN, rank=ranks.VERSION, control=BODY,
                primary="core", interval=60, budget=DAILY, review_every=20,
            ),
        )
        verify(result, source)
    result.update(
        version=VERSION, plan=PLAN, original_plan=study.PLAN, automatic_promotion=False,
        scale_witness=scale_audit.HASH,
    )
    return result


if __name__ == "__main__":
    print(json.dumps(run(), ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str))
