"""Reproduce the frozen annual-disclosure comparison with no vendor access."""

import argparse
import re

from scripts.ingest import annual_issuer_market as issuer, cninfo_annual_market as notices
from scripts.research import (
    annual_stock_scope as scope,
    disclosed_stock_journal as journal,
    disclosed_stock_market as projection,
    replay_disclosed_stock as study,
    replay_pure_rights as scenario,
    replay_pure_stock as base,
)


def load(prefix, packed, body):
    if not re.fullmatch(r"[0-9]{8}-[0-9]{4}", prefix):
        raise ValueError("expected base archive minute")
    result = base.archives._open(f"{prefix}-pure-stock.json.gz", packed, body)
    if base.archives._canonical(result) != body:
        raise ValueError("noncanonical pure-stock account archive")
    base.report._contract(result)
    return result


def run(prefix, packed, body, *, store=None):
    original = load(prefix, packed, body)
    h = base.study.venue.history(base.study.load_market())
    menus, panel = base.prepare(h, progress=base._progress("panel"))
    controls = base.check_legacy(h, menus, progress=base._progress("legacy"))
    if base.encoded(base.rules(panel, controls)) != original["rules"]:
        raise ValueError("changed base rules, rate or controls")
    base.report.summarize(original)
    market, _ = issuer.load(scope.read(projection.SCOPE), progress=base._progress("issuer"))
    enriched, config = projection.prepare(menus, original["rules"], notices.screened(market))
    print("availability", config["disclosures"], config["filing_provenance"], flush=True)
    result = study.personal(
        h, enriched, config, original, progress=base._progress("disclosures"),
    )
    base.report.summarize(result)
    print("journal", base.digest(journal.audit(result, enriched)), flush=True)
    if store:
        base._store(store, "disclosures", result, 20_000_000)
    sidecar = base.encoded(scenario.recover(
        result, h, enriched, study.Book, study.queues, progress=base._progress("rights"),
    ))
    derived = base.rights.apply(result, sidecar)
    base.report.summarize(derived)
    print("derived journal", base.digest(journal.audit(derived, enriched)), flush=True)
    if store:
        base._store(store, "disclosure-rights", sidecar, 5_000_000)
    print("non-subscription", sidecar["affected"], sidecar["completed"], flush=True)
    return result, sidecar


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("prefix", help="yyyyMMdd-HHmm for the pure-stock base archive")
    cli.add_argument("packed", help="trusted original gzip SHA256")
    cli.add_argument("body", help="trusted original canonical account SHA256")
    cli.add_argument("--store", help="yyyyMMdd-HHmm, two bounded local research archives")
    run(**vars(cli.parse_args()))
