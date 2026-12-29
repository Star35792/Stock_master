"""Compare two suppliers without using a derivation as an independent profit figure.

Frozen ex-post coverage only. See inspect() for the per-route amounts, precision,
lineage and conflicts. Nothing here is a historical trading signal.
"""

import json
from collections import Counter, defaultdict
from copy import deepcopy
from datetime import date, datetime
from decimal import Context, Inexact, localcontext
from hashlib import sha256
from itertools import combinations

from scripts.ingest import (
    annual_crosscheck_market as check,
    annual_evidence as store,
    annual_financial_market as annual,
    annual_gap_market as gap,
    collect_annual_profit as archive,
)

VERSION = "annual_direct_reconciliation_v1"
PRIOR = "bd9a02b90b87347bc469af0ca655b3925957852ca85b8b049903009fef7de7d3"
RAW = "d6f5d86512526197a1da472bbce93912581c9916cfec734c1dc1c04739fafd25"
COMPARED = 28_473
INCOME = annual.METRICS["income"]
NET = "net_profit"


def _equation(row, fields):
    delta = check._residual(row, fields)
    return "missing" if delta is None else "verified" if abs(delta) <= annual.CENT else "mismatch"


def _conflicts(channels):
    result = {}
    for field in INCOME:
        unit = annual.EPS_UNIT if field == check.EPS else annual.CENT
        used = {k: v[field] for k, v in channels.items() if v.get(field) is not None}
        for a, b in combinations(used, 2):
            if not annual._match(used[a], used[b], unit):
                result[f"{field}.{a}.{b}"] = (used[a], used[b], used[a]-used[b])
    return result


def inspect(row, item):
    """Reconstruct each income comparison from fresh views, preserving the earlier states."""
    symbol, year = row["symbol"], row["year"]
    refs = row["refs"]
    available = {k: set(v).intersection(annual.METRICS) for k, v in refs.items()}
    common = (
        available["hithink"] == annual.METRICS.keys()
        and available["eastmoney"] | available["f10"] == annual.METRICS.keys()
    )
    cpd = "summary" in refs["eastmoney"]
    routes = {k: row[k] for k in ("hithink", "dmsk", "summary", "f10", "derived")}
    markers = ["issuer_conflict" in row["issues"], "issuer_conflict" in row["original"]["issues"]]
    suspect = set(row["blocked_tables"])
    states = dict(row["states"])
    source, equations, warnings = None, {}, []
    if item is not None:
        batch, received, actual = item
        if (actual["SECUCODE"], int(actual["REPORT_DATE"][:4])) != (symbol, year):
            raise ValueError("different direct profit identity")
        orgs = {v["org_code"] for path in refs.values() for v in path.values() if v["org_code"]}
        markers.append(bool(orgs - {actual["ORG_CODE"]}))
        dates = [datetime.fromisoformat(actual[f]).date() for f in ("NOTICE_DATE", "UPDATE_DATE")
                 if actual[f] is not None]
        if not date(year, 12, 31) < min(dates) <= max(dates) <= received:
            suspect.add(("gincome", "income"))
            warnings.append("inconsistent_dates")
        for origin in refs.values():
            comparable = (r for k, r in origin.items() if k in ("summary", "income"))
            if any(r["days"][0] != dates[0] for r in comparable):
                warnings.append("different_notice_dates")
                break
        equations = dict(
            tax=_equation(actual, ("TOTAL_PROFIT", "INCOME_TAX", "NETPROFIT")),
            attribution=_equation(actual, ("NETPROFIT", "PARENT_NETPROFIT", "MINORITY_INTEREST")),
        )
        if "mismatch" in equations.values():
            suspect.add(("gincome", "income"))
        routes["gincome"] = {k: actual[gap.F10[k]] for k in INCOME}
        source = dict(
            batch=batch, received=received, issuer=actual["ORG_CODE"],
            notice=actual["NOTICE_DATE"], updated=actual["UPDATE_DATE"],
            minority=actual["MINORITY_INTEREST"],
        )
    if any(markers):
        warnings.append("issuer_conflict")
    for field, kind in gap.FIELDS.items():
        if item is not None and (kind == "income" or any(markers)):
            states[field] = gap._field(field, kind, routes, suspect, any(markers))[2]
    return dict(
        key=(symbol, year), common=common, summary=cpd, source=source, equations=equations,
        warnings=warnings, routes=routes, conflicts=_conflicts(routes), states=states,
        blocked=sorted(suspect), previous=row["states"], previous_refs=refs,
    )


def _count(total, case):
    current, old = case["states"], case["previous"]
    total.update(listed=1, common=int(case["common"]), summary=int(case["summary"]),
                 direct_page=int(case["source"] is not None))
    total.update(case["warnings"])
    total.update(f"{k}_{v}" for k, v in case["equations"].items())
    complete = all(case["equations"].get(k) == "verified" for k in ("tax", "attribution"))
    if case["common"] and not case["summary"]:
        total["common_without_summary"] += 1
    if case["summary"] and not case["common"]:
        total["summary_outside_common"] += 1
    if case["common"] and case["source"] is not None:
        total["common_direct_page"] += 1
    for name, members in {**gap.GROUPS, "profit": (NET,), "income": INCOME}.items():
        values = [current[m] for m in members]
        before = all(old[m]["confirmed"] for m in members)
        after = all(x["confirmed"] for x in values)
        for tag, flag in (
            ("old", before), ("direct", all(x["direct_match"] for x in values)),
            ("confirmed", after), ("both_equations", after and complete),
            ("gain", not before and after), ("loss", before and not after),
            ("same_source", any(x["cross"] == "same_source_conflict" for x in values)),
            ("mismatch", any(x["cross"] == "mismatch" for x in values)),
        ):
            total[name+"_"+tag] += int(flag)


def compare(base, rows, proof):
    """Pin all inputs and report the original denominator, including unpaired fiscal years."""
    if (
        base.proof["comparison_sha256"] != PRIOR or proof["observations_sha256"] != RAW
        or store.digest([(k, *rows[k]) for k in sorted(rows)]) != RAW
        or proof["dataset"] != store.GINCOME or proof.get("diagnostic_only") is not True
        or proof.get("pit_verified") is not False or proof.get("automatic_promotion") is not False
        or proof.get("research_only") is not True or proof.get("pages") != 80
        or proof.get("rows") != len(rows) or proof.get("keys_sha256") != store.digest(sorted(rows))
    ):
        raise ValueError("changed direct or prior reconciliation evidence")
    total, by_year, pairs = Counter(), defaultdict(Counter), Counter()
    cohorts = {"common": Counter(), "outside_common": Counter()}
    compared, gains, losses, paired_no_summary, unmatched_summary = [], [], [], [], []
    digest = sha256()
    with localcontext(Context(prec=128)) as ctx:
        ctx.traps[Inexact] = True
        for symbol in sorted(base._base._lives):
            for y in annual.YEARS:
                row = base.lookup(symbol, y)
                if row is None:
                    continue
                key = (symbol, y)
                item = inspect(row, rows.get(key))
                if item["common"]:
                    compared.append(key)
                    if not item["summary"]:
                        paired_no_summary.append(key)
                elif item["summary"]:
                    unmatched_summary.append(key)
                _count(total, item)
                _count(by_year[y], item)
                _count(cohorts["common" if item["common"] else "outside_common"], item)
                pairs.update(item["conflicts"].keys())
                old, new = (all(v["confirmed"] for v in item[k].values())
                            for k in ("previous", "states"))
                if old != new:
                    (gains if new else losses).append(key)
                digest.update(store.digest(item).encode("ascii"))
    if (
        total["listed"] != gap.LISTED or len(compared) != COMPARED
        or total["amounts_old"] != base.proof["total"]["groups"]["amounts"]["confirmed"]
        or total["amounts_confirmed"] != total["amounts_old"] + len(gains)-len(losses)
        or cohorts["common"] + cohorts["outside_common"] != total
    ):
        raise ValueError("unreconciled direct profit denominators")
    return dict(
        version=VERSION, diagnostic_only=True, research_only=True, pit_verified=False,
        automatic_promotion=False, ex_post=True, prior_sha256=PRIOR, source=deepcopy(proof),
        total=dict(total), by_year=dict(by_year), conflicts=dict(pairs), cohorts=cohorts,
        common_sha256=store.digest(compared), gains_sha256=store.digest(gains),
        losses_sha256=store.digest(losses), losses=losses[:20],
        common_without_summary=paired_no_summary[:20],
        summary_without_common=unmatched_summary[:20],
        comparison_sha256=digest.hexdigest(),
    )


if __name__ == "__main__":
    with archive.guard._guard():
        prior = gap.load()
    print(json.dumps(compare(prior, *archive.load()), ensure_ascii=False))
