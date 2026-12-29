"""Offline review of the 691 original-summary requests in the 2135 plan."""

import argparse
import json
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from datetime import date
from hashlib import sha256
from unicodedata import normalize

from app.data_sources import (
    annual_cash_extension as source,
    annual_legacy,
    annual_mirrors,
    annual_report_text as annual,
)
from scripts.ingest import (
    annual_evidence as store,
    annual_issuer_market as im,
    cninfo_annual_market as cn,
    collect_cninfo_annual as scope,
)

DIRECTORIES = {
    "bank": "f2fb264015b05c2d755a4e0450c03f271a3ff53439da3f06a5e2a13029b3c714",
    "ordinary": "9ff242f788b85f04d78d632ef02b31434b414e12ada59091c013c4dd409982b1",
}
ORIGINALS = "11605e01427b1cb877ee1956c7c72a04df22c5eafcea7e63493cbae22aa4b671"


@dataclass(frozen=True, slots=True)
class Document:
    symbol: str
    year: int
    day: date
    invalidated: date | None
    batch_id: int
    official_id: str
    received: date
    pdf_sha256: str
    request_sha256: str
    issue: str | None
    text: str = field(repr=False)


def _decode(event, batch, cap):
    """Validate the original without depending on the outcome of an accounting parser."""
    q = cap.request
    params = q.params
    key = event.symbol, event.year
    if (
        not event.day or event.day.year != event.year + 1
        or q.key not in {req.key for req in event.files}
    ):
        raise ValueError("unmatched annual cash document")
    text, issue = "", None
    try:
        body, digest, _, received = im.filing(event, cap)
        if params.get("audit_only_copy"):
            raise annual.ReportError("copy_only")
        text = annual.extract(body)
        old = params.get("historical_name")
        if old and not annual_legacy.has_name(text, old):
            raise annual.ReportError("wrong_historical_name")
        legal = params.get("legal_name")
        if legal and legal not in annual._compact(normalize("NFKC", text.split("\f", 1)[0])):
            raise annual.ReportError("wrong_issuer_cover")
        review = params.get("review")
        if review != annual_mirrors.REVIEWED.get(params.get("article")):
            raise ValueError("changed issuer review")
        if review and (
            review["pdf_sha256"] != digest or review["exchange_id"] != event.official_id
            or review["pages"] != len(text.rstrip("\f").split("\f"))
        ):
            raise annual.ReportError("changed_reviewed_copy")
    except annual.ReportError as exc:
        digest = cap.packet()["pdf_sha256"]
        received = cap.observed.astimezone(store.SH).date()
        issue, text = exc.reason, ""
    return Document(
        *key, event.day, event.invalidated, batch, event.official_id, received,
        digest, q.key, issue, text,
    )


def _scopes():
    banks, ordinary = scope.banks.read(scope.BANK), scope.ordinary.read(scope.PRIMARY)
    if (len(banks), len(ordinary), len(set(banks) | set(ordinary))) != (124, 567, 691):
        raise ValueError("changed proposal population")
    return {"bank": banks, "ordinary": ordinary}


def _documents(directory, good, progress):
    if directory.keys() != good.keys() or any(len(v) != 1 for v in good.values()):
        raise ValueError("missing or competing annual cash original")
    ids = {v[0]: k for k, v in good.items()}
    if len(ids) != len(good):
        raise ValueError("reused issuer receipt")
    rows = {}
    for i, cap in im._read(tuple(sorted(ids))):
        key = ids[i]
        doc = _decode(directory[key], i, cap)
        if (doc.symbol, doc.year) != key or key in rows:
            raise ValueError("changed issuer key")
        rows[key] = doc
        if progress and (len(rows) % 25 == 0 or len(rows) == len(ids)):
            progress(len(rows), len(ids))
    if rows.keys() != directory.keys():
        raise ValueError("incomplete receipt set")
    return rows


def read(*, progress=None):
    """Use each scope's own reviewed directory and keep PDF decoding outside read locks."""
    directory, good = {}, {}
    for name, keys in _scopes().items():
        with im._guard():
            part, proof = im.issuer.catalog(keys)
            if proof["selection"] != DIRECTORIES[name] or set(keys) != part.keys():
                raise ValueError("changed original filing directory")
            _, _, batches, _ = im.issuer.existing(part)
        directory.update(part)
        good.update(batches)
    return _documents(directory, good, progress)


def version_window(keys, *, directory=None):
    """Verify issuer identities first. A later correction cannot change an earlier receipt."""
    if directory is None:
        with im._guard():
            directory, _ = im.issuer.catalog(keys)
    if set(keys) != directory.keys() or im.issuer.signature(directory) != DIRECTORIES["ordinary"]:
        raise ValueError("changed ordinary disclosure directory")
    selection, evidence = cn.screened_directory(directory)
    proof = dict(evidence, selection=cn.SCREENED_DIRECTORY)
    return selection, proof


def _as_known(doc, event):
    if (
        (event.symbol, event.year) != (doc.symbol, doc.year) or event.day != doc.day
        or event.official_id != doc.official_id
        or event.status not in ("matched", "unresolved_first_notice")
        or event.invalidated is not None and event.invalidated < doc.day
        or doc.invalidated and (not event.invalidated or event.invalidated > doc.invalidated)
    ):
        raise ValueError("inconsistent disclosure window")
    if event.status != "matched":
        return replace(doc, issue=event.status, invalidated=doc.day)
    return replace(doc, invalidated=event.invalidated)


@dataclass(frozen=True, slots=True)
class Row:
    symbol: str
    year: int
    day: date
    invalidated: date | None
    received: date
    batch_id: int
    pdf_sha256: str
    official_id: str
    issue: str | None
    proposal: source.Proposal | None


@dataclass(frozen=True, slots=True)
class Comparison:
    symbol: str
    year: int
    prior_batch: int
    batch: int
    announced: date
    invalidated: date | None
    reason: str | None
    direction: str | None


def _usable(row):
    p = row.proposal
    return row.issue is None and p is not None and (
        (p.symbol, p.year) == (row.symbol, row.year)
        and p.status in {"proposed", "zero"} and p.full_year is not None
        and p.full_year.kind == "annual" and p.full_year_dps is not None
        and p.full_year_dps >= 0 and p.full_year_dps == p.annual_dps
        and p.full_year.pages and (
            p.full_year.tax == "gross" and p.full_year.status == "aggregate"
            or p.full_year.status == "zero" and p.full_year_dps == 0
        )
    )


def _reason(old, new, end):
    if end is not None and end <= new.day:
        return "superseded_before_comparison"
    if not _usable(old) or not _usable(new):
        return "incomplete_full_year"
    return _basis_reason(old.proposal, new.proposal)


def _basis_reason(a, b):
    if a.issuer != b.issuer:
        return "changed_name"
    for p in (a, b):
        if set(p.period_flags) & {"special", "other_period", "stock_distribution"}:
            return "extra_period_or_grant"
        if p.basis.adjustment == "fixed_total" or p.issues:
            return "ambiguous_terms"
        if p.transfer_per_share != 0 or p.bonus_per_share != 0:
            return "unverified_no_stock_distribution"
        if not p.basis.total_shares or not p.basis.eligible_shares:
            return "unknown_denominator"
        if p.basis.total_shares - (p.basis.excluded_shares or 0) != p.basis.eligible_shares:
            return "unverified_exclusion"
    if (
        a.basis.total_shares != b.basis.total_shares
        or a.basis.eligible_shares != b.basis.eligible_shares
    ):
        return "changed_denominator"
    return None


def compare(previous: Row, current: Row) -> Comparison:
    """Two printed plans. An amendment known after comparison ends its validity prospectively."""
    if (
        previous.symbol != current.symbol or previous.year + 1 != current.year
        or previous.day >= current.day or previous.batch_id == current.batch_id
        or previous.pdf_sha256 == current.pdf_sha256
        or any(
            r.day.year != r.year + 1 or r.received < r.day
            or r.invalidated is not None and r.invalidated < r.day
            for r in (previous, current)
        )
    ):
        raise ValueError("expected consecutive original publications of one issuer")
    end = min((d for d in (previous.invalidated, current.invalidated) if d), default=None)
    issue = _reason(previous, current, end)
    change = None
    if issue is None:
        prior, new = previous.proposal.full_year_dps, current.proposal.full_year_dps
        change = "higher" if new > prior else "lower" if new < prior else "same"
    return Comparison(
        current.symbol, current.year, previous.batch_id, current.batch_id, current.day, end,
        issue, change,
    )


def _review(doc):
    issue, proposal = doc.issue, None
    if not issue:
        try:
            proposal = source.parse(doc.text, doc.symbol, doc.year, announced=doc.day)
        except annual.ReportError as exc:
            issue = exc.reason
    return Row(
        doc.symbol, doc.year, doc.day, doc.invalidated, doc.received, doc.batch_id,
        doc.pdf_sha256, doc.official_id, issue, proposal,
    )


def _counts(rows):
    proposals = [r.proposal for r in rows if r.proposal is not None]
    full = [r for r in rows if _usable(r)]
    current = [p for p in proposals if p.current_dps is not None]
    return dict(
        total=len(rows), decoded=len(proposals),
        unreadable=dict(sorted(Counter(r.issue for r in rows if r.issue).items())),
        issues=dict(sorted(Counter(i for p in proposals for i in p.issues).items())),
        full_year=len(full), full_year_zero=sum(r.proposal.full_year_dps == 0 for r in full),
        supplementary_rollups=sum(p.rollup is not None for p in proposals),
        current=len(current), current_zero=sum(p.current_dps == 0 for p in current),
        current_only=sum(p.full_year_dps is None for p in current),
        both=sum(p.full_year_dps is not None for p in current),
        no_current_or_full=sum(
            p.current_dps is None and p.full_year_dps is None for p in proposals
        ),
        periods=dict(sorted(Counter(i for p in proposals for i in p.period_flags).items())),
        paid_interim=sum(any(
            item.kind == "interim" and item.status == "paid" for item in p.parts
        ) for p in proposals),
        paid_special=sum(any(
            item.kind == "special" and item.status == "paid" for item in p.parts
        ) for p in proposals),
        current_per_ten=sum(p.current.per == 10 for p in current),
        current_per_one=sum(p.current.per == 1 for p in current),
        eligible_basis=sum(bool(p.basis.eligible_shares) for p in current),
        total_share_basis=sum(bool(p.basis.total_shares) for p in current),
        current_with_other_period=sum(bool(set(p.period_flags) & {
            "interim", "special", "other_period",
        }) for p in current),
        explicit_grant=sum(bool(p.transfer_per_share or p.bonus_per_share) for p in current),
        no_grant_confirmed=sum(
            p.transfer_per_share == p.bonus_per_share == 0 for p in current
        ),
    )


def _evidence(docs):
    return store.digest([
        (k, d.day, d.invalidated, d.batch_id, d.official_id, d.received, d.pdf_sha256,
         d.request_sha256, d.issue, sha256(d.text.encode("utf-8")).hexdigest())
        for k, d in sorted(docs.items())
    ])


def _summary(rows):
    pairs, upper, supplementary = [], [], []
    for (symbol, year), current in sorted(rows.items()):
        previous = rows.get((symbol, year - 1))
        if previous is None:
            continue
        result = compare(previous, current)
        pairs.append(result)
        if result.invalidated is not None and result.invalidated <= result.announced:
            continue
        if _usable(previous) and _usable(current):
            upper.append(result)
        elif all(r.proposal and r.proposal.rollup for r in (previous, current)):
            supplementary.append(_basis_reason(previous.proposal, current.proposal))
    ok = [p for p in pairs if not p.reason]
    changes = [p for p in ok if p.direction != "same"]
    moves = Counter(p.direction for p in ok)
    years = sorted({p.announced.year for p in changes})
    companies = len({p.symbol for p in changes})
    return dict(
        possible_pairs=len(pairs), full_year_pair_upper_bound=len(upper),
        full_year_pair_issuers=len({p.symbol for p in upper}),
        full_year_pair_signal_years=sorted({p.announced.year for p in upper}),
        supplementary_rollup_pairs=len(supplementary),
        supplementary_basis_exclusions=dict(sorted(Counter(x for x in supplementary if x).items())),
        supplementary_comparable_printed_pairs=supplementary.count(None),
        comparable_printed_pairs=len(ok), changes=len(changes),
        changes_by_direction=dict(sorted(moves.items())),
        change_issuers=companies, signal_years=years,
        excluded=dict(sorted(Counter(p.reason for p in pairs if p.reason).items())),
        printed_matches=[asdict(p) for p in ok],
        numerical_floor_met=bool(
            len(changes) >= 30 and len(years) >= 3 and companies >= 10
            and moves["higher"] >= 10 and moves["lower"] >= 10
        ),
        comparisons_sha256=store.digest([asdict(p) for p in pairs]),
    )


def audit(docs):
    """Reanalyse the identical in-memory source set. No ex-dates or vendor data admitted."""
    scopes = _scopes()
    keys = [key for section in scopes.values() for key in section]
    if set(keys) != docs.keys() or any(k != (d.symbol, d.year) for k, d in docs.items()):
        raise ValueError("changed annual proposal population")
    evidence = _evidence(docs)
    if evidence != ORIGINALS:
        raise ValueError("changed original, disclosure date, or decoded text")
    window, projection = version_window(scopes["ordinary"])
    rows = {
        k: _review(_as_known(docs[k], window[k]) if k in window else docs[k])
        for k in sorted(keys)
    }
    groups = {kind: _counts([rows[k] for k in section]) for kind, section in scopes.items()}
    proof = dict(
        research_only=True, diagnostic_only=True, automatic_promotion=False, pit_verified=False,
        ex_post=True, strategy_input=False, verified_action_path=False,
        directory_sha256=dict(DIRECTORIES), originals_sha256=evidence, screen=projection,
        rows_sha256=store.digest([(k, asdict(v)) for k, v in rows.items()]),
        by_group=groups, total=_counts(list(rows.values())), comparison=_summary(rows),
        invalidated=[(k, r.invalidated) for k, r in rows.items() if r.invalidated],
        earliest_received=min(r.received for r in rows.values()),
    )
    return rows, proof


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--details", action="store_true")
    args = parser.parse_args()
    reviewed, evidence = audit(read())
    if args.details:
        evidence["details"] = [asdict(r) for r in reviewed.values()]
        evidence["comparisons"] = [
            asdict(compare(reviewed[symbol, year - 1], r))
            for (symbol, year), r in reviewed.items() if (symbol, year - 1) in reviewed
        ]
    print(json.dumps(evidence, sort_keys=True, ensure_ascii=False, default=str))
