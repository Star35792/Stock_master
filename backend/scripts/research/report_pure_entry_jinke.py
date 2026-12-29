"""Offline Jinke sensitivity, alongside (never in place of) the frozen entry study."""

import argparse
import json

from scripts.ingest import collect_jinke_restructuring as issuer
from scripts.research import replay_pure_entry_jinke as jinke, report_pure_stock as stock

ARCHIVE = (
    "20261228-2202", "entry-jinke",
    "cdda2641839f06ea5027a2052e9cc25abfcd4d7bb2ef1ccaf52e8a4b2f8ab875",
    "23a00f391356181415e76b2d0d77a4d9fae2bb89933c7770ad006985fae5a9e4",
)


def restore():
    source = stock.restore("entry")
    prefix, _, _, suffix, packed, logical = stock.ARCHIVES["entry"]
    rights = stock._open(prefix, suffix, packed, logical)
    events = stock._open(*ARCHIVE)
    issuer.validate(events["proof"])
    return source, rights, events


def project(source, rights, events, *, non_subscription=False):
    if type(non_subscription) is not bool:
        raise ValueError("explicit boolean settlement mode required")
    record = jinke.apply(
        source, events, proof=events["proof"],
        rights=rights if non_subscription else None,
    )
    stock.compare._contract(record)
    return record, stock.compare.summarize(record)


def report(record, summary, *, interval=60, name=None, baseline=None):
    pairs = list(stock.paired(summary, interval, name=name, baseline=baseline))
    if not pairs:
        raise ValueError("no preregistered sensitivity pair")
    return dict(
        study="entry", plan=record["plan"], start=record["continuous"]["start"],
        end=record["continuous"]["end"], capital=record["capital"],
        research_only=True, automatic_promotion=False, ex_post=True,
        pit_verified=False, tradability_verified=False, survivorship_bias_resolved=False,
        interval=interval, fees_sha256=stock.compare.paired.PERSONAL_FEES,
        non_subscription=bool(record.get("non_subscription")),
        jinke_settlement=record["jinke_settlement"], sensitivity_sha256=ARCHIVE[3],
        continuous={k: v[str(interval)]["continuous"] for k, v in summary["groups"].items()},
        comparisons=pairs,
    )


def build(*, audit=False, non_subscription=False, interval=60, name=None, baseline=None):
    if audit and (non_subscription or interval != 60 or name or baseline):
        raise ValueError("the audit covers both settlement modes and all Jinke comparisons")
    source, rights, events = restore()
    if audit:
        return jinke.audit(source, events, proof=events["proof"], rights=rights)
    record, summary = project(source, rights, events, non_subscription=non_subscription)
    return report(record, summary, interval=interval, name=name, baseline=baseline)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audit", action="store_true")
    parser.add_argument("--non-subscription", action="store_true")
    parser.add_argument("--interval", type=int, choices=(60, 20), default=60)
    parser.add_argument("--name")
    parser.add_argument("--baseline")
    print(json.dumps(stock.replay.encoded(build(**vars(parser.parse_args()))), ensure_ascii=False))
