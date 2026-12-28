"""Two predeclared follow-ups. Hold existing controls and the historical market fixed."""

import argparse
import gzip
import json
from decimal import ROUND_HALF_EVEN, Decimal as D, localcontext
from hashlib import sha256
from pathlib import Path

from scripts.research import (
    main_board_price_queues as stock,
    replay_mixed_accounts as study,
    replay_mixed_sources as second,
)

PLAN = "0ee53b2"
PRICES = "mixed_fixed_sell_controls_v1"
FACTORS = "mixed_price_reversal_v1"
ORIGINAL = "20261228-1337-mixed-second.json.gz"
PACKED = "bf5a5a5fe62037a1980c37754b3716bfa6eb9032fa2320408aaa52fd5c018f23"
BODY = "0339e0b5469dc74a9a4a33697ebdee4db2b1a7cab0f270f18320a6492e6d97e3"
ANCHORS = ("old", "core")
ARMS = ("base", "lag", "rev", "rev_now", "tail", "income", "relative")
SELL = (*ANCHORS, "old_limit", "core_limit", "old_next", "core_next")


def controls():
    blob = (Path("data/backtests")/ORIGINAL).read_bytes()
    if sha256(blob).hexdigest() != PACKED:
        raise ValueError("unexpected second experiment archive")
    raw = gzip.decompress(blob)
    if sha256(raw).hexdigest() != BODY:
        raise ValueError("unexpected second experiment data")
    result = json.loads(raw)
    if (
        result["scale_witness"] != second.scale_audit.HASH or result["plan"] != second.PLAN
        or result["version"] != second.VERSION or not result["research_only"]
    ):
        raise ValueError("unverified control paths")
    return result


def check(result, source):
    for field in ("data", "issuer", "capital", "fill_version", "book_version", "costs",
                  "metrics", "pairs_version", "intervals", "offsets"):
        if second._normalized(result[field]) != source[field]:
            raise ValueError(f"changed follow-up settings: {field}")
    current = [result["continuous"], *result["windows"]]
    previous = [source["continuous"], *source["windows"]]
    if len(current) != 7:
        raise ValueError("missing follow-up windows")
    for now, saved in zip(current, previous, strict=True):
        if now["calendar_sha256"] != saved["calendar_sha256"]:
            raise ValueError("changed follow-up calendar")
        for name in ANCHORS:
            rows = second._arm(now, name)
            if len(rows) != 160 or second._normalized(rows) != second._arm(saved, name):
                raise ValueError(f"non-reproducible follow-up control: {name}")


def _finish(result, version):
    check(result, controls())
    result.update(
        version=version, plan=PLAN, control_plan=second.PLAN, original_plan=study.PLAN,
        automatic_promotion=False, scale_witness=second.scale_audit.HASH,
    )
    return result


def fixed_sells(h=None, *, progress=None):
    from scripts.research import mixed_conditional_account as account

    if account.NAMES != SELL or account.RATE != D(".92"):
        raise ValueError("unregistered fixed price experiment")
    h = h or study.venue.history(study.load_market())
    with localcontext(prec=28, rounding=ROUND_HALF_EVEN):
        result = study.replay(
            h, names=SELL, queues=account.queues, book_class=account.Book, progress=progress,
            proof=dict(
                plan=PLAN, selected=account.VERSION, rate=account.RATE, control=BODY,
                primary="core", interval=60, intraday_verified=False,
            ),
        )
    return _finish(result, PRICES)


def queues(rows, ids, funds, extra):
    previous = second.queues(rows, ids, funds)
    result = {name: previous[name] for name in ANCHORS}
    etfs = tuple(p for p in result["core"].picks if p.source == "fund")
    if tuple(extra) != ARMS:
        raise ValueError("missing or reordered positive stock queues")
    for name in ARMS:
        picks = extra[name]
        if (
            not isinstance(picks, tuple) or len(picks) > 16
            or any(p.source != name or p.score is not None for p in picks)
            or len({p.symbol for p in picks}) != len(picks)
        ):
            raise ValueError("invalid short list for stock decision")
        # Lagged trend picks are allowed to have negative current momentum.
        result[name] = second.Choices(picks+etfs)
    return result


def _verify_shortlists(h, selected, proof):
    digest = stock.digest
    days = h.days[-study.venue.SAMPLE:]
    if (
        stock.ARMS != ARMS or list(selected) != days or proof["sessions"] != len(days)
        or proof["version"] != stock.VERSION or proof["panel"]["version"] != stock.panel.VERSION
        or proof["panel"]["inputs_sha256"] != digest(h.proof)
        or proof["panel"]["calendar_sha256"] != digest(days)
        or digest(proof["daily"]) != proof["daily_sha256"]
        or any(tuple(selected[d]) != ARMS for d in days)
    ):
        raise ValueError("unverified price or eligibility panel")
    for name in ARMS:
        rows = [(d, digest(stock._projection(selected[d][name]))) for d in days]
        if digest(rows) != proof["arms"][name]["after_sha256"]:
            raise ValueError(f"changed short list: {name}")


def factors(h=None, *, progress=None, panel_progress=None):
    h = h or study.venue.history(study.load_market())
    return _factors(h, *stock.build(h, progress=panel_progress), progress=progress)


def _factors(h, selected, proof, *, progress=None):
    """In-memory handoff only. Inputs come from a completed controlled stream."""
    _verify_shortlists(h, selected, proof)
    before = stock.digest(proof)
    with localcontext(prec=28, rounding=ROUND_HALF_EVEN):
        result = study.replay(
            h, names=(*ANCHORS, *ARMS), queues=queues, book_class=second.Book,
            extra_stocks=selected, progress=progress,
            proof=dict(
                plan=PLAN, selected=stock.VERSION, panel=proof, panel_sha256=before, control=BODY,
                primary="rev", interval=60,
            ),
        )
    _verify_shortlists(h, selected, proof)
    if stock.digest(proof) != before:
        raise ValueError("changed panel evidence during replay")
    return _finish(result, FACTORS)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("experiment", choices=("conditions", "factors"))
    run = fixed_sells if parser.parse_args().experiment == "conditions" else factors
    print(json.dumps(run(), ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str))
