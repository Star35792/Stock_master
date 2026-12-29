"""Read authenticated annual receipts for a diagnostic comparison, never a tradable release.

The two Eastmoney datasets belong to the SAME provider. Earnings per share come
from its summary. Its detailed income report exposes no consolidated NETPROFIT.
Amounts are compared in CNY, EPS in CNY/share, without scaling or imputation.
"""

import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal as D, Inexact, localcontext
from hashlib import sha256
from itertools import product
from types import MappingProxyType
from typing import NamedTuple

import duckdb

from app.data_sources import eastmoney_statements as em
from scripts.ingest import (
    annual_evidence as store,
    annual_financial_market as annual,
    collect_annual_checks as checks,
    collect_annual_evidence as archive,
)

VERSION = "annual_statement_crosscheck_v1"
REPORTS = {"BALANCE": "balance", "INCOME": "income", "CASHFLOW": "cash_flow"}
DIRECT = {
    "assets_total": "TOTAL_ASSETS",
    "total_debt": "TOTAL_LIABILITIES",
    "holder_equity_total": "TOTAL_EQUITY",
    "parent_holder_net_profit": "PARENT_NETPROFIT",
    "profit_total": "TOTAL_PROFIT",
    "income_tax_expense": "INCOME_TAX",
    "act_cash_flow_net": "NETCASH_OPERATE",
    "invest_cash_flow_net": "NETCASH_INVEST",
    "financing_cash_flow_net": "NETCASH_FINANCE",
    "cash_equivalents_net_addition": "CCE_ADD",
}
PARENT, EPS = "parent_holder_net_profit", "basic_eps"
CORE = ("assets_total", "net_profit", "act_cash_flow_net")
ACCEPT = {"exact", "rounded"}
EXAMPLE = ("600338.SH", 2023)


class _Detail(NamedTuple):
    ref: annual.Reference
    day: date
    org: str
    state: str
    values: tuple[D | None, ...]


def _listed(lives, symbol, year):
    start, stop = lives.get(symbol, (None, None))
    day = date(year, 12, 31)
    return start is not None and start <= day and (stop is None or stop > day)


def _details(prior, lives, used):
    """Validate every page before filtering to listed stock-years, including unknown symbols."""
    if checks.SCOPE != tuple(product(REPORTS, annual.YEARS, ("SH", "SZ"))):
        raise ValueError("unexpected annual statement scope")
    names = tuple(lives)
    receipts = {}
    for batch, cap in prior.values():
        if (
            type(batch) is not int or batch <= 0 or batch in used
            or cap.observed.tzinfo is None or cap.request.dataset != store.CHECKS
        ):
            raise ValueError("invalid crosscheck receipt")
        used.add(batch)
        receipts[batch] = annual.Reference(
            annual.EM, cap.request.kind, batch, sha256(cap.raw.encode()).hexdigest(),
            cap.observed.astimezone(UTC),
        )
    details, counts, plans = {}, Counter(), []
    for plan in checks.SCOPE:
        report, year, venue = plan
        rows, ids, received, pages = checks.pages(
            plan, prior, names, None, directory=False, collect=False,
        )
        if len(rows) != received or len(ids) != pages or (received-1)//em.PAGE_SIZE+1 != pages:
            raise ValueError("crosscheck page count changed")
        plans.append((report, year, venue, received, tuple(ids)))
        counts[report] += received
        for index, row in enumerate(rows):
            s = row["SECUCODE"]
            if not _listed(lives, s, year):
                continue
            key = (s, year, REPORTS[report])
            if key in details:
                raise ValueError("duplicate annual crosscheck row")
            details[key] = _Detail(
                receipts[ids[index//em.PAGE_SIZE]], date.fromisoformat(row["NOTICE_DATE"][:10]),
                row["ORG_CODE"], row["DATA_STATE"], tuple(row[k] for k in em.NUMERIC[report]),
            )
    if prior or len(receipts) != sum(len(ids) for *_, ids in plans):
        raise ValueError("unexpected annual crosscheck pages")
    return details, dict(
        plans=len(plans), pages=len(receipts), rows=counts, listed_rows=len(details),
        receipts_sha256=store.digest((plans, sorted(receipts.items()))),
    )


def _compare(left, right, unit=annual.CENT):
    if left is None:
        return ("missing" if right is None else "eastmoney_only"), None
    if right is None:
        return "hithink_only", None
    delta = left - right
    if not delta:
        return "exact", delta
    return ("rounded" if annual._match(left, right, unit) else "mismatch"), delta


def _group(states, keys):
    """Mutually exclusive coverage of full vectors, independent of accounting checks."""
    kinds = {states[k] for k in keys}
    if kinds <= ACCEPT:
        return "matched"
    if "mismatch" in kinds:
        return "mismatch"
    if kinds <= ACCEPT | {"hithink_only"}:
        return "hithink_only_complete"
    if kinds <= ACCEPT | {"eastmoney_only"}:
        return "eastmoney_only_complete"
    return "missing" if kinds == {"missing"} else "incomplete"


def _amounts(parts, details, summary):
    hi, raw, residuals = {}, {}, {}
    for report, kind in REPORTS.items():
        part, detail = parts[kind], details[kind]
        keys = annual.METRICS[kind]
        values = part.values if part else (None,) * len(keys)
        hi.update(zip(keys, values, strict=True))
        labels = em.NUMERIC[report]
        raw.update(zip(labels, detail.values if detail else (None,)*len(labels), strict=True))
        residuals.update(em.residuals(report, raw))
    headline = dict(zip((PARENT, EPS), summary.values if summary else (None, None), strict=True))
    east = {k: raw[field] for k, field in DIRECT.items()}
    east.update(net_profit=residuals.pop("net_profit_derived"), basic_eps=headline[EPS])
    if hi.keys() != east.keys() or any(
        not isinstance(v, D) or not v.is_finite() or v.adjusted() >= 26
        or v.as_tuple().exponent < -18
        for v in (*hi.values(), *raw.values(), *headline.values()) if v is not None
    ):
        raise ValueError("unexpected annual financial amount or mapping")
    return hi, east, headline, raw, residuals


def _residual(values, keys):
    first, *rest = [values[k] for k in keys]
    return None if first is None or None in rest else first - sum(rest)


def _inspect(symbol, year, parts, details, summary):
    hi, east, headline, raw, residuals = _amounts(parts, details, summary)
    refs = {"hithink": {}, "eastmoney": {}}
    tables, issues, warnings = {}, set(), set()
    days, issuers = set(), set()

    def register(source, kind, item):
        if not item:
            issues.add(f"missing_{source}.{kind}")
            return
        info = item.ref._asdict()
        if isinstance(item, _Detail):
            stamps = (item.day,)
            info.update(data_state=item.state)
        else:
            stamps = item.days
            info.update(superseded=item.superseded)
            if item.superseded:
                issues.add(f"superseded.{kind}")
        if item.org:
            issuers.add(item.org)
        days.add(stamps[0])
        info.update(days=stamps, org_code=item.org)
        if not date(year, 12, 31) < min(stamps) <= max(stamps) <= (
            item.ref.observed_at.astimezone(store.SH).date()
        ):
            issues.add(f"inconsistent_dates.{source}.{kind}")
        refs[source][kind] = info

    for kind in annual.METRICS:
        left, right = parts[kind], details[kind]
        register("hithink", kind, left)
        register("eastmoney", kind, right)
        tables[kind] = (
            ("both" if right else "hithink_only") if left
            else ("eastmoney_only" if right else "missing")
        )
    register("eastmoney", "summary", summary)
    if len(issuers) > 1:
        issues.add("issuer_conflict")
    if len(days) > 1:
        warnings.add("different_notice_dates")
    states, deltas = {}, {}
    for key in hi:
        unit = annual.EPS_UNIT if key == EPS else annual.CENT
        states[key], deltas[key] = _compare(hi[key], east[key], unit)
        if states[key] not in ACCEPT:
            issues.add(states[key]+"."+key)
    # Summary vs detailed income is a consistency check within ONE vendor.
    headline_state, headline_delta = _compare(hi[PARENT], headline[PARENT])
    same_em, same_em_delta = _compare(east[PARENT], headline[PARENT])
    if headline_state not in ACCEPT:
        issues.add("parent_summary_"+headline_state)
    if same_em not in ACCEPT:
        issues.add("eastmoney_parent_inconsistent" if same_em_delta is not None
                   else "eastmoney_parent_incomplete")
    residuals.update(
        hithink_balance=_residual(hi, annual.METRICS["balance"]),
        hithink_income=_residual(hi, ("profit_total", "income_tax_expense", "net_profit")),
        hithink_cash_unexplained=_residual(
            hi, ("cash_equivalents_net_addition", *annual.METRICS["cash_flow"][:3]),
        ),
    )
    for field, delta in residuals.items():
        if field in ("fx_residual", "hithink_cash_unexplained"):
            if delta is not None and abs(delta) > annual.CENT:
                warnings.add(field)
        elif delta is None:
            issues.add("not_checkable."+field)
        elif abs(delta) > annual.CENT:
            issues.add("unbalanced."+field)
    for source, values in (("hithink", hi), ("eastmoney", east)):
        if (values["assets_total"] is not None and values["assets_total"] <= 0
                or values["total_debt"] is not None and values["total_debt"] < 0):
            issues.add("invalid_balance."+source)
    return dict(
        symbol=symbol, year=year, diagnostic_only=True, pit_verified=False,
        hithink=hi, eastmoney=east, summary=headline, refs=refs, tables=tables,
        eastmoney_other={k: v for k, v in raw.items() if k not in DIRECT.values()},
        eastmoney_derived={"net_profit": "TOTAL_PROFIT - INCOME_TAX"},
        eastmoney_summary_fields=(EPS,), states=states, deltas=deltas,
        parent_summary_state=headline_state, parent_summary_delta=headline_delta,
        eastmoney_parent_delta=same_em_delta, residuals=residuals,
        core=_group(states, CORE), amounts=_group(states, states),
        issues=tuple(sorted(issues)), warnings=tuple(sorted(warnings)),
    )


@dataclass(frozen=True, slots=True)
class Crosscheck:
    """No day-based investment interface. Each caller gets an independent audit record."""

    _lives: MappingProxyType
    _hi: MappingProxyType
    _east: MappingProxyType
    _summaries: MappingProxyType
    _issues: MappingProxyType
    _proof: str
    _prior: MappingProxyType | None = None

    @property
    def proof(self):
        return json.loads(self._proof)

    def issues(self):
        """Issue -> ordered tuple of listed (symbol, fiscal_year) keys. Reasons may overlap."""
        return dict(self._issues)

    def lookup(self, symbol: str, year: int) -> dict | None:
        """Amounts are Decimal. A delta is HiThink less Eastmoney, never an adjustment."""
        if (type(year) is not int or year not in annual.YEARS
                or not _listed(self._lives, symbol, year)):
            return None
        left = {k: self._hi.get((symbol, year, k)) for k in annual.METRICS}
        right = {k: self._east.get((symbol, year, k)) for k in annual.METRICS}
        with localcontext(prec=128) as ctx:
            ctx.traps[Inexact] = True
            row = _inspect(symbol, year, left, right, self._summaries.get((symbol, year)))
        if self._prior:
            changes = {
                k: _change(k, self._prior[symbol, year, k], left[k]) for k in left
                if (symbol, year, k) in self._prior
            }
            if changes:
                row["supplement"] = changes
        return row


def _change(kind, old, new):
    """Compare observed amounts exactly, independently of the cross-provider tolerances."""
    fields = annual.METRICS[kind]

    def evidence(part):
        if part is None:
            return None
        return dict(
            ref=part.ref._asdict(), report_date=part.days[0], superseded=part.superseded,
            values=dict(zip(fields, part.values, strict=True)),
        )

    changed = () if old is None else tuple(
        field for field, a, b in zip(fields, old.values, new.values, strict=True) if a != b
    )
    return dict(
        reason="filled_missing" if old is None else (
            "replaced_late_changed" if changed else "replaced_late_same"
        ),
        before=evidence(old), after=evidence(new), changed_fields=changed,
        report_date_changed=old is not None and old.days != new.days,
    )


def _supplement(base, supplied, used):
    """Validate an already archived HiThink batch projection. Never patch the original map."""
    if not isinstance(supplied, dict):
        raise ValueError("expected a keyed annual supplement")
    previous, overlay, receipts = {}, {}, {}
    counts, years, kinds, changed = Counter(), defaultdict(Counter), defaultdict(Counter), []
    for key, part in supplied.items():
        if type(key) is not tuple or len(key) != 3:
            raise ValueError("invalid supplement key")
        s, year, kind = key
        if (
            type(s) is not str or type(year) is not int or year not in annual.YEARS
            or not _listed(base._lives, s, year) or kind not in annual.METRICS
            or not isinstance(part, annual._Part) or not isinstance(part.ref, annual.Reference)
        ):
            raise ValueError("invalid supplement scope or part")
        old = base._hi.get(key)
        if old is not None and old.days[0] <= old.ref.observed_at.astimezone(store.SH).date():
            raise ValueError("supplement cannot replace an existing timely statement")
        ref = part.ref
        if (
            ref.source != annual.HI or ref.kind != kind or ref.revision is not None
            or type(ref.batch_id) is not int or ref.batch_id <= 0 or ref.batch_id in used
            or not isinstance(ref.sha256, str) or not re.fullmatch("[0-9a-f]{64}", ref.sha256)
            or not isinstance(ref.observed_at, datetime) or ref.observed_at.utcoffset() is None
            or part.superseded is not None or part.org is not None
            or type(part.days) is not tuple or len(part.days) != 1 or type(part.days[0]) is not date
            or not date(year, 12, 31) < part.days[0] <= ref.observed_at.astimezone(store.SH).date()
            or old is not None and ref.observed_at <= old.ref.observed_at
            or type(part.values) is not tuple or len(part.values) != len(annual.METRICS[kind])
            or any(v is not None and (not isinstance(v, D) or not v.is_finite())
                   for v in part.values)
        ):
            raise ValueError("invalid annual supplement receipt, dates or amounts")
        ref = ref._replace(observed_at=ref.observed_at.astimezone(UTC))
        if receipts.setdefault(ref.batch_id, ref) != ref:
            raise ValueError("conflicting supplement batch identity")
        previous[key], overlay[key] = old, part._replace(ref=ref)
        change = _change(kind, old, overlay[key])
        reason = change["reason"]
        counts[reason] += 1
        counts["report_date_changed"] += change["report_date_changed"]
        kinds[kind][reason] += 1
        years[year][reason] += 1
        if change["changed_fields"]:
            changed.append(key)
    proof = dict(
        rows=len(overlay), batches=len(receipts), filled_missing=counts["filled_missing"],
        replaced_late_same=counts["replaced_late_same"],
        replaced_late_changed=counts["replaced_late_changed"],
        report_date_changed=counts["report_date_changed"], changed_keys=sorted(changed),
        by_year=years, by_kind=kinds, receipts_sha256=store.digest(sorted(receipts.items())),
        changes_sha256=store.digest([(k, previous[k], overlay[k]) for k in sorted(overlay)]),
    )
    return MappingProxyType(previous), MappingProxyType(base._hi | overlay), proof


def _counters():
    return dict(
        listed=0, no_blocking_issue=0, tables=defaultdict(Counter), fields=defaultdict(Counter),
        core=Counter(), amounts=Counter(), parent_summary=Counter(),
        issues=Counter(), warnings=Counter(),
    )


def _count(stats, row):
    stats["listed"] += 1
    stats["no_blocking_issue"] += not row["issues"]
    for kind, state in row["tables"].items():
        stats["tables"][kind][state] += 1
    for key, state in row["states"].items():
        stats["fields"][key][state] += 1
    for group in ("core", "amounts"):
        stats[group][row[group]] += 1
    stats["parent_summary"][row["parent_summary_state"]] += 1
    for group in ("issues", "warnings"):
        stats[group].update(row[group])


def _proof(data, pages):
    total, years = _counters(), {y: _counters() for y in annual.YEARS}
    issues, severity, largest = defaultdict(list), defaultdict(Counter), {}
    digest = sha256()
    for symbol in data._lives:
        for year in annual.YEARS:
            row = data.lookup(symbol, year)
            if row is None:
                continue
            digest.update(store.digest(row).encode())
            _count(total, row)
            _count(years[year], row)
            for issue in row["issues"]:
                issues[issue].append((symbol, year))
            for field, state in row["states"].items():
                if state != "mismatch":
                    continue
                delta = row["deltas"][field]
                distance = delta.copy_abs()
                unit = annual.EPS_UNIT if field == EPS else annual.CENT
                if distance <= unit:
                    band = "sign_or_zero"
                elif field == EPS:
                    band = "over_eps_unit"
                else:
                    band = "through_1" if distance <= 1 else (
                        "through_10000" if distance <= 10000 else "over_10000"
                    )
                severity[field][band] += 1
                if field not in largest or distance > largest[field]["delta"].copy_abs():
                    largest[field] = dict(symbol=symbol, year=year, delta=delta)
    for stats in (total, *years.values()):
        groups = (stats["core"], stats["amounts"], stats["parent_summary"],
                  *stats["tables"].values(), *stats["fields"].values())
        if any(c.total() != stats["listed"] for c in groups):
            raise ValueError("unreconciled annual coverage")
    by_issue = {k: tuple(v) for k, v in sorted(issues.items())}
    proof = dict(
        version=VERSION, dataset=store.CHECKS, research_only=True, ex_post=True,
        diagnostic_only=True, pit_verified=False, automatic_promotion=False,
        cash_fx_reconciled=False, amount_unit="CNY", eps_unit="CNY/share",
        tolerance={"amount": str(annual.CENT), "eps": str(annual.EPS_UNIT)},
        core_fields=CORE, eastmoney_direct=DIRECT,
        eastmoney_derived={"net_profit": "TOTAL_PROFIT - INCOME_TAX"},
        eastmoney_summary_fields=(EPS,), delta_direction="hithink_minus_eastmoney",
        symbols=len(data._lives), pages=pages, total=total, by_year=years,
        mismatch_bands=severity, largest_mismatches=largest,
        revision_example=data.lookup(*EXAMPLE), universe_sha256=store.digest(data._lives.copy()),
        comparison_sha256=digest.hexdigest(), issues_sha256=store.digest(by_issue),
    )
    return MappingProxyType(by_issue), json.dumps(
        proof, sort_keys=True, default=str, allow_nan=False,
    )


def load_crosscheck(*, supplement=None) -> Crosscheck:
    """Use archived local batches only. Release each set of raw pages before opening the next."""
    names, original = archive.load()
    used = set()
    summaries = annual._summaries(names, original, used)
    hi = dict(annual._early(names, original, used))
    if original:
        raise ValueError("unrecognized annual evidence")
    with duckdb.connect(str(store.path()), read_only=True, config={
        "threads": 1, "memory_limit": "192MB", "max_temp_directory_size": "0B",
    }) as db:
        lives = annual._catalog(db, names)
        hi.update(annual._recent(db, names))
    checked, prior = archive.load(dataset=store.CHECKS)
    if checked != names:
        raise ValueError("different annual crosscheck universe")
    used.update(p.ref.batch_id for p in hi.values())
    east, pages = _details(prior, lives, used)
    parts = tuple(map(MappingProxyType, (lives, hi, east, summaries)))
    data = Crosscheck(*parts, MappingProxyType({}), "{}")
    if supplement is None:
        return Crosscheck(*parts, *_proof(data, pages))
    previous, merged, info = _supplement(data, supplement, used)
    original_proof = json.loads(_proof(data, pages)[1])
    info.update(
        base_comparison_sha256=original_proof["comparison_sha256"],
        base_issues_sha256=original_proof["issues_sha256"],
    )
    patched = data._lives, merged, data._east, data._summaries
    alternative = Crosscheck(*patched, MappingProxyType({}), "{}", previous)
    index, encoded = _proof(alternative, pages)
    proof = json.loads(encoded)
    proof["supplement"] = info
    return Crosscheck(*patched, index, json.dumps(proof, sort_keys=True), previous)


if __name__ == "__main__":
    print(json.dumps(load_crosscheck().proof, sort_keys=True))
