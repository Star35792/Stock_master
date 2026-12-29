"""Compare already archived BaoStock Q4 values with offline, dated annual observations."""

import json
from collections import Counter, defaultdict
from collections.abc import Mapping
from datetime import date
from decimal import Context, Decimal as D, Inexact, localcontext
from hashlib import sha256

from app.data_sources import baostock_annual as bao
from scripts.ingest import annual_direct_profit_market as pm

VERSION = "baostock_annual_comparison_v2"
TABLES = {"profit": "income", "cash": "cash_flow", "balance": "balance"}
INDICATORS = {"netProfit": "profit", "CFOToNP": "cash", "liabilityToAsset": "balance"}
INPUTS = {
    "netProfit": (("income", "net_profit"),),
    "CFOToNP": (("cash_flow", "act_cash_flow_net"), ("income", "net_profit")),
    "liabilityToAsset": (("balance", "total_debt"), ("balance", "assets_total")),
}
EXCLUDED = ("blocked_table", "issuer_conflict", "same_source_conflict")
CENT, HALF_UNIT = D("0.01"), D("0.0000005")
NOTES = (
    "只比较本次查询的公司财年。未请求、未返回、字段空白和数值零分别统计。",
    "沪深主板金额按人民币元理解，原接口不提供币种字段。公告日不代表首次抓取或当时已知。",
    "netProfit 仅对照净利润。归母净利润另列。MBRevenue 与营业收入、epsTTM 与基本每股收益不互换。",
    "东财 F10 和 DMSK 同源。DMSK 净利润由利润总额减所得税推导，不能算作直接披露。",
    "F10 重叠数和参考金额保留原始观测。被拒的表、东财机构冲突和同源字段冲突不计可比数。",
    "经营现金净额与净利润的比率同时检查现金流量表和利润表。东财冲突不影响独立来源。",
    "CFOToNP 暂按经营现金净额除以净利润，liabilityToAsset 按负债除以资产，按小数六位半个末位比较。",
    "比率仅作侧证，分母、修订和取整口径可能不同。原件现金流与 BaoStock 净利润须同日披露才作检验。",
    "仅做差异诊断。不能据此推导缺失金额、认定历史版本、覆盖原值或批准交易。",
)


def _amount(value):
    if value is not None and (
        not isinstance(value, D) or not value.is_finite() or value.adjusted() >= 26
        or not -18 <= value.as_tuple().exponent < 26
    ):
        raise ValueError("invalid annual diagnostic amount")
    return value


def _status(metric, seen, numerator, denominator=None, *, excluded=None):
    """Use signed differences and exact cross products. Never reconstruct an undisclosed amount."""
    _amount(numerator)
    _amount(denominator)
    if seen is None:
        return "missing_value"
    ratio = metric != "netProfit"
    if numerator is None or ratio and denominator is None:
        return "missing_reference"
    if excluded:
        return excluded
    if ratio:
        if not denominator:
            return "zero_denominator"
        if metric == "liabilityToAsset" and denominator < 0:
            return "invalid_denominator"
        delta, tolerance = seen*denominator-numerator, HALF_UNIT*abs(denominator)
    else:
        if (seen > 0) != (numerator > 0) or (seen < 0) != (numerator < 0):
            return "conflict"
        delta, tolerance = seen-numerator, CENT
    if not delta:
        return "exact"
    return "rounded" if abs(delta) <= tolerance else "conflict"


def _group(rows):
    groups, batches = defaultdict(dict), set()
    for (symbol, year, kind), (batch, record) in rows.items():
        bao._request(symbol, year, kind)
        if type(batch) is not int or batch <= 0 or batch in batches:
            raise ValueError("invalid or repeated BaoStock receipt")
        batches.add(batch)
        if record is not None:
            if (
                not isinstance(record, bao.Annual)
                or (record.symbol, record.year, record.kind) != (symbol, year, kind)
                or record.stat_date != date(year, 12, 31) or type(record.pub_date) is not date
                or record.pub_date <= record.stat_date
            ):
                raise ValueError("unmatched annual BaoStock record")
            for value in record.values.values():
                _amount(value)
        groups[symbol, year][kind] = batch, record
    return groups


def _references(metric, base):
    for provider in ("hithink", "f10", "dmsk"):
        values = base.get(provider, {})
        if metric == "liabilityToAsset":
            yield provider, values.get("total_debt"), values.get("assets_total")
            continue
        name = "dmsk_derived" if provider == "dmsk" else provider
        profit = base.get("derived", {}) if provider == "dmsk" else values
        if metric == "netProfit":
            yield name, profit.get("net_profit"), None
        else:
            yield name, values.get("act_cash_flow_net"), profit.get("net_profit")


def _excluded(metric, provider, blocked, issuer_conflict, states):
    source = "eastmoney" if provider in ("dmsk", "dmsk_derived") else provider
    if source != "hithink" and issuer_conflict:
        return "issuer_conflict"
    if any((source, kind) in blocked for kind, _ in INPUTS[metric]):
        return "blocked_table"
    if source != "hithink":
        # The summary supplies parent profit and EPS only. Each compared amount
        # here has at most two Eastmoney paths, F10 and DMSK (including derived).
        # A rejected path alone must not invalidate the remaining one.
        for kind, field in INPUTS[metric]:
            state = states.get(field, {})
            if "issuer_conflict" in (state.get("cross"), state.get("same_source")):
                return "issuer_conflict"
            disagreement = (
                state.get("same_source") == "mismatch"
                or state.get("cross") == "same_source_conflict"
            )
            if disagreement and not any((path, kind) in blocked for path in ("eastmoney", "f10")):
                return "same_source_conflict"
    return None


def _original(origin, key):
    if origin is None:
        return None
    report = origin.report
    if (
        (report.symbol, report.year) != key or type(origin.day) is not date
        or not date(key[1], 12, 31) < origin.day <= origin.received
    ):
        raise ValueError("different issuer original or invalid disclosure date")
    return dict(
        batch=origin.batch_id, sha256=origin.sha256, day=origin.day,
        parent=_amount(report.parent_holder_net_profit), cash=_amount(report.act_cash_flow_net),
        revenue=_amount(report.revenue), basic_eps=_amount(report.basic_eps),
    )


def _case(key, items, base, original, kinds, fields, comparisons):
    values, dates, batches, issues = {}, {}, {}, set()
    blocked = {(source, table) for source, table in base.get("blocked_tables", ())}
    issuer_conflict = "issuer_conflict" in base.get("issues", ())
    upstream = base.get("states", {})
    overlap, empty = [], []
    f10_refs = {
        kind: {k: ref.get(k) for k in ("batch_id", "notice_date", "update_date")}
        for kind, ref in base.get("refs", {}).get("f10", {}).items()
    }
    for kind, (batch, record) in items.items():
        batches[kind] = batch
        if record is None:
            empty.append(kind)
            issues.add("no_record."+kind)
        else:
            dates[kind] = record.pub_date
            values.update(record.values)
            if original and record.pub_date != original["day"]:
                issues.add("different_notice."+kind)
        reference = f10_refs.get(TABLES[kind])
        both = record is not None and reference is not None
        same_notice = different_notice = False
        if both:
            overlap.append(kind)
            if reference["notice_date"] is not None:
                same_notice = record.pub_date.isoformat() == str(reference["notice_date"])[:10]
                different_notice = not same_notice
                if different_notice:
                    issues.add("different_f10_notice."+kind)
        kinds[kind].update(dict(
            requested=1, returned=record is not None, empty=record is None, f10_overlap=both,
            same_f10_notice=same_notice, different_f10_notice=different_notice,
            dated_original=record is not None and original is not None,
        ))
        for field in bao.FIELDS[kind][3:]:
            fields[field].update(dict(
                requested=1, present=values.get(field) is not None, no_record=record is None,
                zero=record is not None and values[field] == 0,
                blank=record is not None and values[field] is None,
            ))
    if len(set(dates.values())) > 1:
        issues.add("different_publication_dates")
    if not base:
        issues.add("outside_annual_panel")
    states = {}
    for metric, kind in INDICATORS.items():
        if kind not in items:
            continue
        status = {}
        seen = values.get(metric)
        for provider, numerator, denominator in _references(metric, base):
            status[provider] = _status(
                metric, seen, numerator, denominator,
                excluded=_excluded(metric, provider, blocked, issuer_conflict, upstream),
            )
        # The original supplies operating cash, never a guessed net profit from parent profit.
        if metric == "CFOToNP" and original:
            if seen is not None and values.get("netProfit") is not None and not (
                dates["cash"] == dates["profit"] == original["day"]
            ):
                status["issuer_cash_bao_profit"] = "different_notice"
            else:
                status["issuer_cash_bao_profit"] = _status(
                    metric, seen, original["cash"], values.get("netProfit"),
                )
        for provider, result in status.items():
            comparisons[metric][provider][result] += 1
            if result in ("conflict", "zero_denominator", "invalid_denominator", *EXCLUDED):
                issues.add(f"{result}.{metric}.{provider}")
        states[metric] = status
    return dict(
        symbol=key[0], year=key[1], batches=batches, pub_dates=dates, no_record=sorted(empty),
        blocked_tables=sorted(blocked), issuer_conflict=issuer_conflict,
        unrequested=sorted(set(TABLES)-set(items)), f10_overlap=sorted(overlap),
        f10_target=base.get("targeted", False), f10_refs=f10_refs, original=original,
        observed={k: values.get(k) for k in (*INDICATORS, "MBRevenue", "epsTTM") if k in values},
        net_profit_references={p: v for p, v, _ in _references("netProfit", base)},
        parent_references={
            p: base.get(p, {}).get("parent_holder_net_profit")
            for p in ("hithink", "dmsk", "f10", "summary")
        },
        states=states, issues=sorted(issues),
    )


def compare(gap_market, rows, originals=None):
    """Return a JSON-ready diagnostic grouped by symbol/year, with separate vendor routes.

    rows maps (symbol, year, kind) to (positive batch id, Annual or None).
    originals, if supplied, is the verified annual_issuer_market.Market.originals mapping.
    The caller retains the unmodified receipts and their actual observation timestamps.
    """
    if not isinstance(rows, Mapping) or (
        originals is not None and not isinstance(originals, Mapping)
    ):
        raise ValueError("expected keyed annual evidence")
    groups = _group(rows)
    by_key, exceptions = {}, defaultdict(list)
    kinds = {k: Counter() for k in TABLES}
    fields = {k: Counter() for keys in bao.FIELDS.values() for k in keys[3:]}
    comparisons = {k: defaultdict(Counter) for k in INDICATORS}
    with localcontext(Context(prec=128)) as ctx:
        ctx.traps[Inexact] = True
        for key in sorted(groups):
            base = gap_market.lookup(*key)
            if base is not None and (base["symbol"], base["year"]) != key:
                raise ValueError("different annual gap record")
            origin = _original(originals.get(key), key) if originals is not None else None
            case = _case(key, groups[key], base or {}, origin, kinds, fields, comparisons)
            label = f"{key[0]}/{key[1]}"
            by_key[label] = case
            for reason in case["issues"]:
                exceptions[reason].append(label)
    for routes in comparisons.values():
        for counts in routes.values():
            for outcome in ("exact", "rounded", "conflict", *EXCLUDED):
                counts.setdefault(outcome, 0)
            counts["excluded"] = sum(counts[reason] for reason in EXCLUDED)
            counts["agree"] = counts["exact"] + counts["rounded"]
            counts["comparable"] = counts["agree"] + counts["conflict"]
    packed = json.dumps(by_key, sort_keys=True, default=str, separators=(",", ":"))
    return dict(
        version=VERSION, sdk=bao.SDK_VERSION, diagnostic_only=True, research_only=True,
        pit_verified=False, automatic_promotion=False, currency_verified=False,
        company_years=len(groups), requested=len(rows),
        returned=sum(v["returned"] for v in kinds.values()),
        f10_overlap=sum(bool(v["f10_overlap"]) for v in by_key.values()),
        f10_targets=sum(v["f10_target"] for v in by_key.values()),
        originals=sum(v["original"] is not None for v in by_key.values()),
        by_kind=kinds, fields=fields, indicators=comparisons, exceptions=dict(exceptions),
        comparison_sha256=sha256(packed.encode()).hexdigest(), by_key=json.loads(packed),
        footnotes=list(NOTES),
    )


# The collect_baostock_annual plan in lexical order, independent of arrival order.
DIRECT_SCOPE = "b82bc55c8e9c21f1827a12fda76508ebf607d148b4d72e04667186303d7b3d78"
BAO_PROFIT = "ed4d6c0f1694be3f6a90bb09e0033cfd87589acdaa69090d77d3b2b92ddc4864"
DIRECT_PAIRS = {
    "bao_gincome": ("bao", "gincome"),
    "bao_hithink": ("bao", "hithink"),
    "hithink_gincome": ("hithink", "gincome"),
}
COMPARABLE = ("exact", "rounded", "conflict")


def _direct_case(key, items, base, direct):
    """Keep original signed amounts and source-specific rejection reasons."""
    symbol, year = key
    if base is not None and (base["symbol"], base["year"]) != key:
        raise ValueError("different annual gap record")
    batch, profit = items.get("profit", (None, None))
    info = pm.inspect(base, direct) if base is not None else None
    ref = base["refs"]["hithink"].get("income") if base else None
    raw = direct[2] if direct else None
    values = dict(
        bao=profit.values["netProfit"] if profit else None,
        hithink=_amount(base["hithink"][pm.NET]) if base else None,
        gincome=_amount(raw["NETPROFIT"]) if raw else None,
    )
    dates = dict(
        bao=profit.pub_date if profit else None, hithink=ref["days"][0] if ref else None,
        gincome=date.fromisoformat(raw["NOTICE_DATE"][:10]) if raw else None,
    )
    batches = dict(bao=batch, hithink=ref["batch_id"] if ref else None,
                   gincome=direct[0] if direct else None)
    if any(
        value is not None and (type(dates[name]) is not date or batches[name] is None)
        for name, value in values.items()
    ):
        raise ValueError("missing annual profit lineage")
    blocked = info["blocked"] if info else []
    warnings = info["warnings"] if info else ["outside_annual_panel"]
    equations = info["equations"] if info else {}
    state = info["states"][pm.NET] if info else {}
    excluded = {}
    if ("hithink", "income") in blocked:
        excluded["hithink"] = "blocked_table"
    if info is None:
        excluded["gincome"] = "outside_annual_panel"
    elif "issuer_conflict" in warnings:
        excluded["gincome"] = "issuer_conflict"
    elif ("gincome", "income") in blocked:
        excluded["gincome"] = "blocked_table"
    elif state["same_source"] == "mismatch" or state["cross"] == "same_source_conflict":
        excluded["gincome"] = "same_source_conflict"

    pairs = {}
    for name, (left, right) in DIRECT_PAIRS.items():
        a, b = values[left], values[right]
        status = _status("netProfit", a, b, excluded=excluded.get(left) or excluded.get(right))
        pairs[name] = dict(
            status=status, delta=a-b if a is not None and b is not None else None,
            same_day=dates[left] == dates[right] if dates[left] and dates[right] else None,
        )
    comparable = all(pair["status"] in COMPARABLE for pair in pairs.values())
    # Rounding is not transitive. The middle value may agree with both extremes.
    agree = [k for k, pair in pairs.items() if pair["status"] in ("exact", "rounded")]
    if not comparable:
        status, pattern = "incomplete", None
    elif len(agree) == len(pairs):
        status = "exact" if all(p["status"] == "exact" for p in pairs.values()) else "rounded"
        pattern = "all_agree"
    else:
        status = "conflict"
        pattern = "agree_" + "_and_".join(agree) if agree else "none_agree"
    if batch is None or profit is None:
        bao_input = "unrequested" if batch is None else "no_record"
    elif values["bao"] is None:
        bao_input = "blank"
    else:
        bao_input = "value" if values["bao"] else "zero"
    return dict(
        symbol=symbol, year=year, values=values, pub_dates=dates, batches=batches,
        bao_input=bao_input,
        gincome_issuer=raw["ORG_CODE"] if raw else None,
        gincome_received=direct[1] if direct else None,
        gincome_updated=raw["UPDATE_DATE"] if raw else None,
        hithink_received=ref["observed_at"] if ref else None,
        blocked_tables=blocked, warnings=warnings, excluded=excluded, equations=equations,
        both_equations=all(equations.get(k) == "verified" for k in ("tax", "attribution")),
        same_source=state.get("same_source"),
        same_source_conflicts={
            k: v for k, v in info["conflicts"].items()
            if k.startswith("net_profit.") and ".hithink." not in k
        } if info else {},
        pairs=pairs,
        three_way=dict(
            status=status, pattern=pattern,
            same_day=len(set(dates.values())) == 1 if None not in dates.values() else None,
        ),
    )


def _direct_stats():
    def counts():
        return Counter(
            comparable=0, agree=0, conflict=0, exact=0, rounded=0, excluded=0,
            same_day=0, same_day_agree=0, same_day_conflict=0,
            different_day=0, different_day_agree=0, different_day_conflict=0,
        )

    return dict(
        coverage=Counter(),
        pairs={name: counts() for name in DIRECT_PAIRS}, three_way=counts(),
        pairs_both_equations={name: counts() for name in DIRECT_PAIRS},
        three_way_both_equations=counts(),
    )


def _direct_count(stats, case):
    coverage = stats["coverage"]
    coverage.update(company_years=1, both_equations=int(case["both_equations"]))
    coverage["bao_"+case["bao_input"]] += 1
    coverage.update(k+"_present" for k, v in case["values"].items() if v is not None)
    coverage.update(k+"_"+v for k, v in case["equations"].items())
    coverage.update(k+"_"+v for k, v in case["excluded"].items())
    for name, result in {**case["pairs"], "three_way": case["three_way"]}.items():
        for suffix in ("", "_both_equations") if case["both_equations"] else ("",):
            counts = (stats["three_way"+suffix] if name == "three_way"
                      else stats["pairs"+suffix][name])
            status = result["status"]
            counts[status] += 1
            if status not in COMPARABLE:
                counts["excluded"] += 1
                continue
            timing = "same_day" if result["same_day"] else "different_day"
            agreement = "conflict" if status == "conflict" else "agree"
            counts["comparable"] += 1
            counts["agree"] += int(agreement == "agree")
            counts[timing] += 1
            counts[timing+"_"+agreement] += 1
            if name == "three_way" and status == "conflict":
                counts["conflict_"+result["pattern"]] += 1
                counts[timing+"_conflict_"+result["pattern"]] += 1


def compare_direct(gap_market, bao_rows, direct_rows, direct_proof):
    """Audit direct consolidated net profit using only previously verified offline receipts.

    Pass the accepted mapping from collect_baostock_annual.load, including empty
    replies. The collector owns the immutable publication-versus-receipt check.
    """
    if not all(isinstance(x, Mapping) for x in (bao_rows, direct_rows, direct_proof)):
        raise ValueError("expected keyed annual evidence")
    groups = _group(bao_rows)
    keys = sorted(groups)
    if pm.store.digest(keys) != DIRECT_SCOPE:
        raise ValueError("changed BaoStock company-year population")
    observations = [
        (key, batch, (row.pub_date, row.values["netProfit"]) if row else None)
        for key, (batch, row) in sorted(bao_rows.items()) if key[-1] == "profit"
    ]
    if pm.store.digest(observations) != BAO_PROFIT:
        raise ValueError("changed BaoStock direct profit receipts")
    verified = pm.compare(gap_market, direct_rows, direct_proof)
    if {v[0] for v in bao_rows.values()}.intersection(v[0] for v in direct_rows.values()):
        raise ValueError("reused supplier batch")
    total, by_year, by_key = _direct_stats(), defaultdict(_direct_stats), {}
    with localcontext(Context(prec=128)) as ctx:
        ctx.traps[Inexact] = True
        for key in keys:
            case = _direct_case(key, groups[key], gap_market.lookup(*key), direct_rows.get(key))
            by_key[f"{key[0]}/{key[1]}"] = case
            _direct_count(total, case)
            _direct_count(by_year[str(key[1])], case)
    packed = json.dumps(by_key, sort_keys=True, default=str, separators=(",", ":"))
    return dict(
        version="baostock_direct_profit_audit_v1", sdk=bao.SDK_VERSION,
        diagnostic_only=True, research_only=True, ex_post=True, pit_verified=False,
        automatic_promotion=False, currency_verified=False, company_years=len(keys),
        scope_sha256=DIRECT_SCOPE, bao_profit_sha256=BAO_PROFIT,
        prior_sha256=verified["prior_sha256"],
        direct_sha256=verified["source"]["observations_sha256"],
        reconciliation_sha256=verified["comparison_sha256"],
        total=total, by_year=dict(by_year), comparison_sha256=sha256(packed.encode()).hexdigest(),
        by_key=json.loads(packed), footnotes=[
            "仅核对三家供应商的合并净利润原列。东财其他接口和派生值仅用于检查同源冲突。",
            "各差额按字段名顺序用左值减右值。同号且差额绝对值不超过一分钱才算吻合。",
            "三方共识要求三对均可比且均吻合。两式缺项不等于验证通过，两式均通过的子集另列。",
            "BaoStock 未提供币种。披露日相同不证明历史版本一致或当时可得，不修原值，不生成信号。",
        ],
    )
