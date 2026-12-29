"""Cross-check announcement dates and competing versions. Never rewrite prior disclosures."""

from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import replace
from datetime import date
from types import MappingProxyType

from scripts.ingest import (
    annual_evidence as store,
    annual_issuer as issuer,
    annual_issuer_market as filings,
    collect_cninfo_annual as source,
)

VERSION = "annual_cninfo_dates_audit_v1"
SCREEN = "20261228-2049-annual-version-screen"
RECEIPTS = "14f50baaa98738d3410205523d4c07c1e94c152ec95d131762aa7485873cf35c"
COMPARISON = "55c08d0a5651b69a6132e6c92f6349ef68203aa75023144bec5ee61e1685ed9b"
SCREENED_DIRECTORY = "41489d5a35c16c3915911faa551ba74ad3a589dcb4741fb3b3060660bbf6f362"
SCREEN_BINDING = MappingProxyType(dict(
    plan=SCREEN, comparison_sha256=COMPARISON, receipts_sha256=RECEIPTS,
    changes_sha256="ee56b65f37a404aaeb0c18bb28fbe64fa4fc03ad8418684f66cc20162ddb0e9b",
))


def valid_screen(provenance):
    notice = provenance.get("screen")
    return isinstance(notice, dict) and all(
        notice.get(k) == v for k, v in SCREEN_BINDING.items()
    )


def _case(target, filing, items, *, no_code=False):
    symbol, y = target
    if (
        (filing.symbol, filing.year) != target or any(x.symbol != symbol for x, _ in items)
        or (no_code and items)
    ):
        raise ValueError("unexpected CNINFO issuer")
    valid = [(x, i) for x, i in items if x.year == y]
    notices = sorted(
        ((x.day, x.article, x.kind, i) for x, i in valid if x.kind in ("summary", "full")),
    )
    changes = sorted((x.day, x.article, i) for x, i in valid if x.kind == "revision")
    summaries = [(x.day, x.article) for x, _ in valid if x.kind == "summary"]
    primary = min((x[0] for x in notices), default=None)
    dates = [d for d, _ in summaries]
    exchange = filing.day
    if no_code:
        status = "no_code"
    elif filing.status != "matched" or not exchange:
        status = "no_exchange_pair"
    elif not notices:
        status = "no_typed_notice"
    elif primary < exchange:
        status = "earlier_filing"
    elif primary > exchange:
        status = "later_filing"
    elif changes and changes[0][0] <= exchange:
        status = "contemporaneous_revision"
    elif dates.count(exchange) > 1:
        status = "multiple_summaries"
    elif exchange not in dates:
        status = "full_only"
    elif symbol.endswith(".SZ") and (exchange, filing.official_id) not in summaries:
        status = "same_day_other_id"
    else:
        status = "same_summary_day"
    return dict(
        exchange=exchange, current_status=filing.status, status=status,
        chronological_notices=notices, revisions=changes, invalidated=filing.invalidated,
        indirect_revisions=sorted(
            (x.day, x.article, i) for x, i in valid if x.kind == "indirect_revision"
        ),
        untitled=sum(x.year is None for x, _ in items),
        possible_new_revisions=[
            (day, article, batch) for day, article, batch in changes
            if exchange and exchange <= day < date(y+2, 5, 1)
            and (filing.invalidated is None or day < filing.invalidated)
        ],
    )


def compare(market, *, cohort="all"):
    """The public disclosure index is not another independent financial statement."""
    return compare_many({"market": market}, cohort=cohort)["market"]


def screened(market):
    """Create a separate research view. Later corrections can only curtail availability."""
    if (
        not isinstance(market, filings.Market) or "screen" in market.proof
        or market.proof["version"] != filings.VERSION
    ):
        raise ValueError("expected unscreened annual market")
    market.verify()
    directory, screen = screened_directory(market.directory)
    proof = deepcopy(market.proof)
    proof["screen"] = screen
    proof["directory"]["selection"] = issuer.signature(directory)
    result = replace(market, directory=directory, proof=proof)
    result.verify()
    return result


def screened_directory(original):
    """Share the frozen version window without requiring successful statement parsing."""
    check = _compare_directory(original, *_catalogue("all"))
    receipt = check["receipts"]
    if (
        receipt["receipts_sha256"] != RECEIPTS or check["comparison_sha256"] != COMPARISON
        or store.digest(check["by_key"]) != COMPARISON
        or check["queried"] != len(original)
    ):
        raise ValueError("changed supplementary notice coverage")
    directory = dict(original)
    changes = []
    for (symbol, year), entry in original.items():
        key = f"{symbol}/{year}"
        case = check["by_key"][key]
        if entry.status != "matched":
            continue
        if entry.day is None or case["status"] not in {
            "same_summary_day", "full_only", "no_typed_notice", "contemporaneous_revision",
        }:
            raise ValueError("unresolved first announcement")
        # May no longer admits this old fiscal year as a current observation.
        # The previous close can still be an April anchor for a transition.
        # Keep the May dates for that check. The frozen panel resumes in May
        # every year and a revision affects only closes *after* its date.
        conflicts = list(case["possible_new_revisions"])
        conflicts.extend(
            (day, article, batch) for day, article, batch in case.get("revisions", ())
            if day.year == year + 2 and day.month == 5
            and (entry.invalidated is None or day < entry.invalidated)
        )
        if case["status"] == "contemporaneous_revision" and (
            not conflicts or conflicts[0][0] != entry.day
        ):
            raise ValueError("unresolved competing edition")
        if not conflicts:
            continue
        day = min(d for d, _, _ in conflicts)
        if day < entry.day or entry.invalidated is not None and day >= entry.invalidated:
            raise ValueError("inconsistent version window")
        directory[symbol, year] = replace(entry, invalidated=day)
        changes.append((key, entry.invalidated, day, tuple(conflicts)))
    screen = dict(
        plan=SCREEN, original_selection=issuer.signature(original),
        receipts_sha256=RECEIPTS, comparison_sha256=COMPARISON, coverage=check["coverage"],
        updated=len(changes), changes_sha256=store.digest(sorted(changes)),
        same_day=sum(directory[s, y].invalidated == old.day for (s, y), old in
                     original.items() if directory[s, y] != old),
    )
    if not valid_screen({"screen": screen}) or issuer.signature(directory) != SCREENED_DIRECTORY:
        raise ValueError("unexpected screened directory")
    return MappingProxyType(directory), screen


def compare_many(markets, *, cohort="all"):
    """Compare every supplied cohort against one read of the same verified catalogue."""
    if not markets:
        raise ValueError("missing disclosure scopes")
    for market in markets.values():
        market.verify()
    jobs, receipt = _catalogue(cohort)
    return {label: _compare(market, jobs, receipt) for label, market in markets.items()}


def _catalogue(cohort):
    jobs, receipt = source.collect(cohort)
    if (
        receipt["not_fetched"] or receipt["quarantined"]
        or receipt["diagnostic_only"] is not True or receipt["research_only"] is not True
        or receipt["pit_verified"] is not False or receipt["automatic_promotion"] is not False
        or len(set(receipt["no_code"])) != len(receipt["no_code"])
        or len(jobs) != receipt["archived_companies"]
        or len(jobs) + len(set(receipt["no_code"])) != receipt["companies"]
        or set(jobs).intersection(receipt["no_code"])
    ):
        raise ValueError("incomplete or unverified supplementary index")
    return jobs, receipt


def _compare(market, jobs, receipt):
    return _compare_directory(market.directory, jobs, receipt)


def _compare_directory(directory, jobs, receipt):
    counts, issues, by_key = Counter(), defaultdict(list), {}
    for key, target in sorted(directory.items()):
        s, y = key
        if s not in jobs and s not in receipt["no_code"]:
            raise ValueError("catalogue does not cover disclosure scope")
        record = _case(key, target, jobs.get(s, ()), no_code=s in receipt["no_code"])
        label = f"{s}/{y}"
        by_key[label] = record
        condition = record["status"]
        counts[condition] += 1
        if condition != "same_summary_day":
            issues[condition].append(label)
        if record["possible_new_revisions"]:
            issues["possible_new_revisions"].append(label)
        if record["indirect_revisions"]:
            issues["indirect_revisions"].append(label)
    return dict(
        diagnostic_only=True, research_only=True, automatic_promotion=False, pit_verified=False,
        version=VERSION, receipts=receipt, coverage=dict(counts), issues=dict(issues),
        compared=len(by_key), queried=len(by_key)-counts["no_code"],
        comparison_sha256=store.digest(by_key), by_key=by_key,
    )
