"""Run the separate personal-rate bank experiment against an authenticated original."""

import argparse

from scripts.research import (
    bank_stock_journal as journal,
    bank_stock_market as projection,
    replay_bank_stock as study,
    replay_pure_rights as scenario,
    replay_pure_stock as base,
)
from scripts.research.run_disclosed_stock import load


def run(prefix, packed, body, *, store=None):
    original = load(prefix, packed, body)
    h = base.study.venue.history(base.study.load_market())
    menus, panel = base.prepare(h, progress=base._progress("panel"))
    controls = base.check_legacy(h, menus, progress=base._progress("legacy"))
    if base.encoded(base.rules(panel, controls)) != original["rules"]:
        raise ValueError("changed base rate, panel or control paths")
    base.report.summarize(original)
    market, _ = projection.load(progress=base._progress("bank issuer"))
    enriched, config = projection.prepare(menus, original["rules"], market)
    print("availability", config["disclosures"], config["filing_provenance"], flush=True)
    result = study.personal(h, enriched, config, original, progress=base._progress("bank"))
    base.report.summarize(result)
    print("journal", base.digest(journal.audit(result, enriched)), flush=True)
    if store:
        base._store(store, "bank", result, 20_000_000)
    sidecar = base.encoded(scenario.recover(
        result, h, enriched, study.Book, study.queues, progress=base._progress("bank rights"),
    ))
    derived = base.rights.apply(result, sidecar)
    base.report.summarize(derived)
    print("derived journal", base.digest(journal.audit(derived, enriched)), flush=True)
    if store:
        base._store(store, "bank-rights", sidecar, 5_000_000)
    print("non-subscription", sidecar["affected"], sidecar["completed"], flush=True)
    return result, sidecar


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("prefix", help="yyyyMMdd-HHmm of the pure-stock base")
    parser.add_argument("packed", help="trusted original gzip SHA256")
    parser.add_argument("body", help="trusted canonical SHA256")
    parser.add_argument("--store", help="yyyyMMdd-HHmm, bounded local archives")
    run(**vars(parser.parse_args()))
