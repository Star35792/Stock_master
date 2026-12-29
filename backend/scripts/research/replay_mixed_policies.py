"""Predeclared stock selection, timing and position ablations, one tariff per run."""

import argparse
import json
from decimal import ROUND_HALF_EVEN, localcontext

from scripts.research import (
    compare_mixed_pairs as comparison,
    mixed_policy_book as strategy,
    mixed_policy_panel as panel,
    replay_mixed_accounts as study,
    replay_mixed_scoped_rights as reference,
)

NAMES, PLAN, VERSION = strategy.NAMES, strategy.PLAN, strategy.VERSION
digest = strategy.digest
FINGERPRINTS = ("execution_sha256", "holdings_sha256")
TURN_EQUIVALENCE = (
    ("turn", "inc_combo"), ("round_turn", "inc_round"),
    ("round_turn_fee", "round_fee"), ("turn_fee", "fee"),
)


def rules(proof, tariff):
    if tariff not in strategy.BOOKS:
        raise ValueError("unknown stock and fund brokerage")
    return dict(
        version=VERSION, plan=PLAN, cost_plan=strategy.COST_PLAN,
        baseline=strategy.BASELINE, primary=strategy.PRIMARY, interval=60,
        selection=panel.equity.VERSION, timing=panel.timing.VERSION,
        positions=strategy.positions.VERSION, fee_bps=str(strategy.positions.FEE_BPS),
        policy_map={name: dict(spec._asdict()) for name, spec in strategy.POLICIES.items()},
        review=panel.timing.REVIEW, conditional=False, tariff=tariff,
        previous=reference.BODY, panel=proof, panel_sha256=digest(proof),
    )


def _arm(window, name, interval=None, *, strip=False):
    rows = strategy.prior.second._arm(window, name, interval)
    if len(rows) != (160 if interval is None else 80):
        raise ValueError("missing policy accounts")
    if strip:
        for row in rows:
            if "blocked" in row:
                continue
            for k in FINGERPRINTS:
                if not row.pop(k, None):
                    raise ValueError("missing economic path fingerprint")
    return digest(rows)


def _verify(result, previous, tariff):
    if (
        result["names"] != NAMES or len(result["windows"]) != 6
        or result["rules"]["tariff"] != tariff or previous["plan"] != reference.scope.PLAN
        or previous["version"] != reference.scope.VERSION
        or result["automatic_promotion"] is not False
    ):
        raise ValueError("unexpected policy experiment")
    for k in ("data", "issuer", "capital", "fill_version", "book_version", "metrics",
              "pairs_version", "intervals", "offsets", "scale_witness"):
        if digest(result[k]) != digest(previous[k]):
            raise ValueError(f"changed mixed-account contract: {k}")
    expected = comparison.PERSONAL_FEES if tariff == "huaxin" else comparison.FEES
    if comparison._digest(result["costs"]) != expected:
        raise ValueError("changed policy costs")

    for batch, ref in zip(result["batches"], previous["batches"], strict=True):
        if (
            any(str(batch[k]) != str(ref[k]) for k in ("start", "end", "sessions"))
            or batch["stock_universe"] == ref["stock_universe"] and digest(batch) != digest(ref)
        ):
            raise ValueError("changed market observations in a common batch")

    for window, original in zip(
        [result["continuous"], *result["windows"]],
        [previous["continuous"], *previous["windows"]], strict=True,
    ):
        if window["calendar_sha256"] != original["calendar_sha256"]:
            raise ValueError("changed replay calendar")
        for name, anchor in TURN_EQUIVALENCE:
            if _arm(window, name, 20) != _arm(window, anchor, 20):
                raise ValueError("turn changed an ordinary twenty-session rebalance")
        if tariff == "legacy":
            for name in ("old", strategy.BASELINE):
                if _arm(window, name, strip=True) != _arm(original, name):
                    raise ValueError(f"changed historical account: {name}")


def _run(h, closes, proof, *, tariff, progress=None):
    """In-memory handoff of the fully verified panel, reused for the two fee schedules."""
    days = h.days[-study.venue.SAMPLE:]
    spec = rules(proof, tariff)
    if panel.evidence(days, closes) != proof:
        raise ValueError("unverified daily stock and timing evidence")
    with localcontext(prec=28, rounding=ROUND_HALF_EVEN):
        result = study.replay(
            h, names=NAMES, queues=strategy.queues, book_class=strategy.BOOKS[tariff],
            extra_stocks=closes, progress=progress, proof=spec,
        )
    if digest(panel.evidence(days, closes)) != spec["panel_sha256"]:
        raise ValueError("changed selections or timing during replay")
    result.update(
        version=VERSION, plan=PLAN, original_plan=study.PLAN,
        automatic_promotion=False, scale_witness=strategy.prior.second.scale_audit.HASH,
    )
    previous = reference.origin._open(reference.ORIGINAL, reference.PACKED, reference.BODY)
    _verify(result, previous, tariff)
    return result


def run(*, tariff="huaxin", progress=None, panel_progress=None):
    """Reconstruct the 1,440-day study from verified market inputs, without writing files."""
    if tariff not in strategy.BOOKS:
        raise ValueError("unknown brokerage")
    h = study.venue.history(study.load_market())
    return _run(h, *panel.build(h, progress=panel_progress), tariff=tariff, progress=progress)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tariff", choices=tuple(strategy.BOOKS), default="huaxin")
    print(json.dumps(
        run(tariff=parser.parse_args().tariff), ensure_ascii=False, sort_keys=True,
        separators=(",", ":"), allow_nan=False, default=str,
    ))
