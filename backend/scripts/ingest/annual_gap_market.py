"""Read-only annual gap diagnostics. F10, detailed statements and CPD share one vendor.

Keep the supplied revisions, original comparisons and full evidence chains intact.
No observation here establishes what was known at a past trading decision.
"""

import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Context, Decimal as D, Inexact, localcontext
from hashlib import sha256
from itertools import combinations
from types import MappingProxyType

from scripts.ingest import (
    annual_crosscheck_market as check,
    annual_evidence as store,
    annual_financial_market as annual,
    collect_annual_missing as missing,
)
from scripts.ingest.collect_annual_gaps import read_supplement

VERSION = "annual_gap_diagnostics_v1"
LISTED = 29_766
FIELDS = {key: kind for kind, keys in annual.METRICS.items() for key in keys}
F10 = {**check.DIRECT, "net_profit": "NETPROFIT", check.EPS: "BASIC_EPS"}
ANCHORS = (check.PARENT, "act_cash_flow_net", "assets_total", "total_debt")
CORE = (*ANCHORS, "net_profit")
GROUPS = {"anchors": ANCHORS, "core": CORE, "amounts": tuple(FIELDS)}


def _checked(base, rows, proof):
    """Bind even an incomplete run to its planned gaps and verified raw observations."""
    scope = missing._scope(base._lives, base._summaries)
    targets = frozenset(scope.targets)
    if (
        base.proof["total"]["listed"] != LISTED or proof["dataset"] != store.MISSING
        or proof["version"] != missing.f10.VERSION or proof["pit_verified"] is not False
        or proof["raw_only"] is not True or proof["targets"] != len(targets)
        or proof["targets_sha256"] != store.digest(scope.targets)
        or proof["received"] != len(rows)
        or proof["observations_sha256"] != store.digest(sorted(rows.items()))
        or FIELDS.keys() != F10.keys()
    ):
        raise ValueError("different annual universe, F10 targets or evidence")
    batches, frozen = {}, {}
    for (symbol, year, kind), (ref, row) in rows.items():
        if (
            type(year) is not int or (symbol, year) not in targets or kind not in annual.METRICS
            or not isinstance(ref, annual.Reference) or ref.source != annual.EM or ref.kind != kind
            or type(ref.batch_id) is not int or ref.batch_id <= 0 or ref.revision is not None
            or not re.fullmatch("[0-9a-f]{64}", ref.sha256) or ref.observed_at.utcoffset() is None
            or batches.setdefault(ref.batch_id, (symbol, ref)) != (symbol, ref)
            or row["SECUCODE"] != symbol or row["REPORT_DATE"][:10] != f"{year}-12-31"
            or row["REPORT_TYPE"] != "年报" or row["CURRENCY"] != "CNY" or not row["ORG_CODE"]
            or any(
                not isinstance(v, D) or not v.is_finite() or v.adjusted() >= 26
                or v.as_tuple().exponent < -18
                for k in missing.f10.NUMERIC[kind] if (v := row[k]) is not None
            )
        ):
            raise ValueError("invalid F10 annual observation")
        frozen[symbol, year, kind] = ref, MappingProxyType(dict(row))
    return targets, MappingProxyType(frozen)


def _project(base, rows):
    values, other, refs = dict.fromkeys(FIELDS), {}, {}
    issues = set()
    for kind, keys in annual.METRICS.items():
        item = rows.get((base["symbol"], base["year"], kind))
        if not item:
            continue
        ref, row = item
        stamps = tuple(
            datetime.fromisoformat(row[k]).date() for k in ("NOTICE_DATE", "UPDATE_DATE")
            if row[k] is not None
        )
        if (
            row["NOTICE_DATE"] is None or min(stamps) <= date(base["year"], 12, 31)
            or max(stamps) > ref.observed_at.astimezone(store.SH).date()
        ):
            issues.add("inconsistent_dates.f10."+kind)
        refs[kind] = dict(
            **ref._asdict(), days=stamps, org_code=row["ORG_CODE"], org_type=row["ORG_TYPE"],
            notice_date=row["NOTICE_DATE"], update_date=row["UPDATE_DATE"],
        )
        values.update({key: row[F10[key]] for key in keys})
        other.update({k: row[k] for k in missing.f10.NUMERIC[kind] if k not in F10.values()})
    issuers = {
        r["org_code"] for group in (*base["refs"].values(), refs)
        for r in group.values() if r["org_code"]
    }
    if len(issuers) > 1:
        issues.add("issuer_conflict")
    return values, other, refs, issues


def _quality(base, f10, other, extra):
    """Flag invalid evidence separately from numeric agreement, without changing base issues."""
    invalid = set()
    for issue in (*base["issues"], *extra):
        if issue.startswith("inconsistent_dates."):
            _, source, kind = issue.split(".")
            invalid.add((source, kind))
        elif issue.startswith("superseded."):
            invalid.add(("hithink", issue.split(".")[1]))
        elif issue.startswith("invalid_balance."):
            invalid.add((issue.split(".")[1], "balance"))
    for kind, fields in (
        ("balance", annual.METRICS["balance"]),
        ("income", ("profit_total", "income_tax_expense", "net_profit")),
    ):
        for source, values in (("hithink", base["hithink"]), ("f10", f10)):
            delta = check._residual(values, fields)
            if delta is not None and abs(delta) > annual.CENT:
                invalid.add((source, kind))
    for label, kind in (("balance_residual", "balance"), ("cash_change_residual", "cash_flow")):
        delta = base["residuals"][label]
        if delta is not None and abs(delta) > annual.CENT:
            invalid.add(("eastmoney", kind))
    if (
        f10["assets_total"] is not None and f10["assets_total"] <= 0
        or f10["total_debt"] is not None and f10["total_debt"] < 0
    ):
        invalid.add(("f10", "balance"))
    if "END_CCE" in other:
        delta = check._residual(
            {**other, "CCE_ADD": f10["cash_equivalents_net_addition"]},
            ("END_CCE", "BEGIN_CCE", "CCE_ADD"),
        )
        if delta is not None and abs(delta) > annual.CENT:
            invalid.add(("f10", "cash_flow"))
    return invalid


def _field(name, kind, channels, invalid, issuer_conflict):
    """Compare every available pair. A rounded match to one row cannot hide a conflict."""
    unit = annual.EPS_UNIT if name == check.EPS else annual.CENT
    left = channels["hithink"][name]
    east = {
        path: channels[path][name] for path in ("dmsk", "summary", "f10", "gincome", "derived")
        if channels.get(path, {}).get(name) is not None
    }
    comparisons = [check._compare(a, b, unit)[0] for a, b in combinations(east.values(), 2)]
    if comparisons and issuer_conflict:
        same = "issuer_conflict"
    elif comparisons:
        same = "mismatch" if "mismatch" in comparisons else (
            "rounded" if "rounded" in comparisons else "exact"
        )
    else:
        same = "single" if east else "missing"
    basis = next(iter(east), None) if same != "mismatch" and not issuer_conflict else None
    right = east.get(basis)
    state, delta = check._compare(left, right, unit)
    if issuer_conflict and east:
        state = "issuer_conflict"
    elif same == "mismatch":
        state = "same_source_conflict"
    elif left is not None and right is not None:
        compared = [check._compare(left, value, unit)[0] for value in east.values()]
        if "mismatch" in compared:
            state = "mismatch"
        elif "rounded" in compared:
            state = "rounded"
    blocked = ("hithink", kind) in invalid or any(
        (path if path in ("f10", "gincome") else "eastmoney",
         "summary" if path == "summary" else kind)
        in invalid for path in east
    )
    direct = state in check.ACCEPT and basis != "derived"
    return right, delta, dict(
        basis=basis, same_source=same, cross=state, direct_match=direct,
        confirmed=direct and not blocked, blocked=blocked,
    )


def _lookup(base, rows, targeted):
    f10, other, refs, issues = _project(base, rows)
    invalid = _quality(base, f10, other, issues)
    channels = dict(
        hithink=base["hithink"], dmsk={k: base["eastmoney"][k] for k in check.DIRECT},
        summary=base["summary"], f10=f10, derived={"net_profit": base["eastmoney"]["net_profit"]},
    )
    east, deltas, states = {}, {}, {}
    before = {**channels, "f10": {}} if refs else None
    for key, kind in FIELDS.items():
        east[key], deltas[key], state = _field(
            key, kind, channels, invalid, "issuer_conflict" in issues,
        )
        prior = state if before is None else _field(
            key, kind, before, invalid, "issuer_conflict" in base["issues"],
        )[2]
        state["confirmed_before"] = prior["confirmed"]
        states[key] = state
        if not state["confirmed"]:
            reason = state["cross"]
            if reason in check.ACCEPT:
                reason = "quality" if state["blocked"] else "derived_only"
            issues.add(f"{reason}.{key}")
    overlaps = {}
    for kind, keys in annual.METRICS.items():
        if kind in refs and kind in base["refs"]["eastmoney"]:
            direct = [k for k in keys if k in check.DIRECT]
            comparisons = {
                k: check._compare(channels["dmsk"][k], f10[k])[0] for k in direct
            }
            status = check._group(comparisons, direct)
            overlaps[kind] = "issuer_conflict" if "issuer_conflict" in issues else {
                "hithink_only_complete": "dmsk_only_complete",
                "eastmoney_only_complete": "f10_only_complete",
            }.get(status, status)
    return dict(
        symbol=base["symbol"], year=base["year"], targeted=targeted, **channels,
        eastmoney=east, eastmoney_other=base["eastmoney_other"], f10_other=other,
        refs={**base["refs"], "f10": refs}, states=states, deltas=deltas, dmsk_f10=overlaps,
        issues=tuple(sorted(issues)), blocked_tables=tuple(sorted(invalid)),
        original=base, diagnostic_only=True, pit_verified=False,
    )


def _stats():
    return dict(
        listed=0, tables=defaultdict(Counter), fields=defaultdict(Counter),
        groups=defaultdict(Counter), issues=Counter(),
    )


def _verification(values):
    before = all(v["confirmed_before"] for v in values)
    after = all(v["confirmed"] for v in values)
    return dict(
        agreement=all(v["cross"] in check.ACCEPT for v in values),
        direct_match=all(v["direct_match"] for v in values),
        confirmed_before=before, confirmed=after, unresolved=not after,
        confirmed_gain=after and not before, confirmed_loss=before and not after,
    )


def _count(stats, row):
    stats["listed"] += 1
    stats["issues"].update(row["issues"])
    states = row["states"]
    hi, dmsk, extra = (
        {k for k in annual.METRICS if k in row["refs"][path]}
        for path in ("hithink", "eastmoney", "f10")
    )
    all_kinds = annual.METRICS.keys()
    stats["groups"]["three_tables"].update(dict(
        hithink=hi == all_kinds, dmsk=dmsk == all_kinds, f10=extra == all_kinds,
        eastmoney_union=dmsk | extra == all_kinds,
        f10_added=dmsk != all_kinds and dmsk | extra == all_kinds,
        both_suppliers=hi == all_kinds and dmsk | extra == all_kinds,
    ))
    for name, val in states.items():
        hi, dmsk, summary, f10, derived = (
            row[path].get(name) is not None
            for path in ("hithink", "dmsk", "summary", "f10", "derived")
        )
        before = dmsk or summary or derived
        union = before or f10
        counts = stats["fields"][name]
        counts.update(dict(
            hithink=hi, dmsk=dmsk, summary=summary, f10=f10, derived=derived,
            eastmoney_before=before, eastmoney_union=union, f10_added=f10 and not before,
            direct_added=f10 and not (dmsk or summary), both_suppliers=hi and union,
            neither=not (hi or union), one_supplier=hi != union, **_verification([val]),
        ))
        counts["same_source_"+val["same_source"]] += 1
        counts["cross_"+val["cross"]] += 1
    for idx, groups in (("tables", annual.METRICS), ("groups", GROUPS)):
        for kind, keys in groups.items():
            if idx == "tables":
                a, b, c = (kind in row["refs"][k] for k in ("hithink", "eastmoney", "f10"))
                stats[idx][kind].update(dict(
                    hithink=a, dmsk=b, f10=c, eastmoney_union=b or c, f10_added=c and not b,
                    both_suppliers=a and (b or c), neither=not (a or b or c),
                    one_supplier=a != (b or c), dmsk_f10_overlap=b and c,
                ))
                if b and c:
                    stats[idx][kind]["dmsk_f10_"+row["dmsk_f10"][kind]] += 1
            checked = [states[k] for k in keys]
            stats[idx][kind].update(dict(
                **_verification(checked),
                same_source_conflict=any(
                    v["same_source"] in ("mismatch", "issuer_conflict") for v in checked
                ),
                cross_conflict=any(v["cross"] == "mismatch" for v in checked),
            ))


def _reconcile(stats):
    for category in ("fields", "tables", "groups"):
        for name, c in stats[category].items():
            if name == "three_tables":
                continue
            if (
                c["confirmed"] + c["unresolved"] != stats["listed"]
                or not c["confirmed"] <= c["direct_match"] <= c["agreement"] <= stats["listed"]
                or c["confirmed_before"]+c["confirmed_gain"]-c["confirmed_loss"] != c["confirmed"]
                or category != "groups" and (
                    c["both_suppliers"] + c["one_supplier"] + c["neither"] != stats["listed"]
                    or c["confirmed"] > c["both_suppliers"]
                )
            ):
                raise ValueError("unreconciled annual provider coverage")


@dataclass(frozen=True, slots=True)
class GapMarket:
    _base: check.Crosscheck
    _rows: MappingProxyType
    _targets: frozenset
    _issues: MappingProxyType
    _proof: str

    @property
    def proof(self):
        return json.loads(self._proof)

    def lookup(self, symbol: str, year: int) -> dict | None:
        """Fresh Decimal values and evidence for comparisons against original annual reports."""
        base = self._base.lookup(symbol, year)
        if base is None:
            return None
        with localcontext(Context(prec=128)) as ctx:
            ctx.traps[Inexact] = True
            return _lookup(base, self._rows, (symbol, year) in self._targets)

    def issues(self):
        return dict(self._issues)

    def unresolved(self, field=None, *, targets_only=False):
        """Ordered symbol/year keys for a field, table, group, or any unresolved amount."""
        keys_for = {**GROUPS, **annual.METRICS}
        if field is not None and field not in FIELDS and field not in keys_for:
            raise ValueError("unknown annual field")
        wanted = keys_for.get(field, (field,))
        keys = {
            key for reason, group in self._issues.items()
            if field is None or reason.rsplit(".", 1)[-1] in wanted for key in group
        }
        return tuple(sorted(keys & self._targets if targets_only else keys))


def load() -> GapMarket:
    """Use only the existing offline, receipt-verified readers. Accept partial F10 coverage."""
    base = check.load_crosscheck(supplement=read_supplement())
    rows, source = missing.load()
    targets, frozen = _checked(base, rows, source)
    result = GapMarket(base, frozen, targets, MappingProxyType({}), "{}")
    total, selected = _stats(), _stats()
    indexed, digest = defaultdict(list), sha256()
    for symbol in sorted(base._lives):
        for year in annual.YEARS:
            row = result.lookup(symbol, year)
            if row is None:
                continue
            _count(total, row)
            if row["targeted"]:
                _count(selected, row)
            for issue in row["issues"]:
                indexed[issue].append((symbol, year))
            digest.update(store.digest((symbol, year, row["states"], row["issues"])).encode())
    if total["listed"] != LISTED or selected["listed"] != len(targets):
        raise ValueError("incomplete annual gap coverage")
    _reconcile(total)
    _reconcile(selected)
    index = {reason: tuple(keys) for reason, keys in sorted(indexed.items())}
    proof = dict(
        version=VERSION, diagnostic_only=True, research_only=True, ex_post=True,
        pit_verified=False, automatic_promotion=False, vendors=(annual.HI, annual.EM),
        same_vendor=("dmsk", "summary", "f10"), fields=FIELDS, groups=GROUPS,
        derived={"net_profit": "TOTAL_PROFIT - INCOME_TAX"},
        independent_suppliers_required=2, amount_unit="CNY", eps_unit="CNY/share",
        tolerance=base.proof["tolerance"], f10_fields=F10, f10=source,
        base_comparison_sha256=base.proof["comparison_sha256"],
        total=total, targets=selected, issues_sha256=store.digest(index),
        comparison_sha256=digest.hexdigest(),
    )
    return replace(
        result, _issues=MappingProxyType(index), _proof=json.dumps(proof, sort_keys=True),
    )


if __name__ == "__main__":
    print(json.dumps(load().proof, ensure_ascii=False, sort_keys=True))
