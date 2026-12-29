"""Expose verified group loan-quality fields on the B watchlist, with two clocks."""

from collections import Counter

from sqlalchemy.orm import Session

from app.repositories.market.security_industry_history import (
    SecurityIndustryHistoryRepository,
    resolve_industries_by_date,
)
from scripts.ingest import annual_issuer_market as filings, collect_annual_missing as gaps
from scripts.research import (
    bank_stock_policy as policy,
    bank_stock_scope as scope,
    disclosed_stock_market as ordinary,
)

SCOPE = "74a78ff7988b894179ea37050a18fb15b663144a73023dc59c931e562a8448a8"


def load(*, progress=None):
    return filings.load(scope.read(SCOPE), bank=True, progress=progress)


def _intervals(symbols):
    with filings.store.control() as con, Session(bind=con) as db:
        return SecurityIndustryHistoryRepository().load_intervals(db, symbols=symbols)


def labels(menus):
    """Audit every possible holding day. No backfilling a current industry label."""
    first = {}
    for d, menu in menus.items():
        for pick in menu.close["income"]:
            if pick.industry in policy.BANKS:
                first.setdefault(pick.symbol, d)
    source = gaps._read(lambda: _intervals(set(first)))
    daily = resolve_industries_by_date(source, list(menus), fallback=None)
    days, covered = Counter(), Counter()
    mismatched, unknown, simultaneous, samples = 0, 0, 0, []
    for d, menu in menus.items():
        seen = [(s, daily[d].get(s)) for s, t in sorted(first.items()) if t <= d]
        mismatched += sum(
            p.symbol in first and (
                p.industry not in policy.BANKS or p.industry != daily[d].get(p.symbol)
            )
            for p in menu.close["income"]
        )
        identities = {code for _, code in seen if code in policy.BANKS}
        unknown += sum(code not in policy.BANKS for _, code in seen)
        simultaneous += len(identities) > 1
        days.update(identities)
        covered.update(code for _, code in seen if code in policy.BANKS)
        samples.append((d, seen))
    return dict(
        symbols=len(first), days=dict(days), watched=dict(covered), unclassified=unknown,
        overlapping_days=simultaneous, mismatched=mismatched,
        history_sha256=filings.store.digest(samples),
    )


def _item(record):
    report = record.report
    if report.basis != "group":
        raise ValueError("not consolidated bank data")
    return policy.Observation(
        report.symbol, report.year, record.day, record.batch_id, record.sha256,
        report.parent_holder_net_profit, report.prior_parent_holder_net_profit,
        report.npl_ratio, report.prior_npl_ratio, report.provision_coverage,
        report.prior_provision_coverage,
    )


def project(menus, market, *, strict=True):
    if policy.BANKS != scope.LABELS:
        raise ValueError("bank label mismatch")
    return ordinary._project(
        menus, market, strict=strict, version=filings.BANK_VERSION, industries=policy.BANKS,
        queues=("income",), item_builder=_item,
    )


def prepare(menus, base_rules, market):
    from scripts.research import replay_bank_stock as study

    expected = scope.read(SCOPE)
    if (
        scope._json(scope.witness(menus, base_rules["panel"])) != scope.FILE.read_bytes()
        or tuple(sorted(market.directory)) != expected
        or market.proof["scope_sha256"] != scope.KEYS
        or market.proof["stock_years"] != len(expected)
        or market.proof["issues"].get("uncollected", 0)
    ):
        raise ValueError("changed bank procurement scope or uncollected original")
    identity = labels(menus)
    if any(identity[k] for k in ("unclassified", "overlapping_days", "mismatched")):
        raise ValueError("ambiguous industry budget in the bank watch")
    strict, local = project(menus, market)
    if any(strict.values()):
        raise ValueError("separate preregistration required for local observations")
    reports, coverage = project(menus, market, strict=False)
    augmented, proof = study.prepare(menus, reports)
    listed = coverage["shortlisted"]["income"]
    if (
        proof["bank_candidates"] != sum(listed.values())
        or proof["bank_complete"] != listed.get("available", 0)
        or sum(listed.values()) != 6865
    ):
        raise ValueError("bank exposure changed across the market projection")
    source = dict(
        market.proof, shortlist_scope_sha256=SCOPE, local_clock=local,
        reconstructed=coverage, timing="close_after_announcement", industry_audit=identity,
    )
    return augmented, study.rules(base_rules, proof, source)
