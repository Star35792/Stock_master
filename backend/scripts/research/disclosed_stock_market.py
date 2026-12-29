"""Build dated stock menus from the authenticated annual issuer market only."""

from collections import Counter
from types import MappingProxyType

from scripts.ingest import annual_issuer_market as filings, cninfo_annual_market as notices
from scripts.research import (
    annual_stock_scope as scope,
    disclosed_stock_policy as policy,
    replay_disclosed_stock as replay,
)

SCOPE = "d1e9169b06d2687e7f3edb8258af368df962ba20ac7d09fe48e2faeb363c4246"


def _item(record):
    report = record.report
    return policy.Observation(
        report.symbol, report.year, record.day, record.batch_id, record.sha256,
        report.revenue, report.parent_holder_net_profit, report.adjusted_parent_profit,
        report.act_cash_flow_net, report.prior,
    )


def project(menus, market, *, strict=True):
    """No names are tracked before first entry to a prespecified ordinary shortlist."""
    return _project(
        menus, market, strict=strict, version=filings.VERSION, industries=policy.ORDINARY,
        queues=("income", "value"), item_builder=_item,
    )


def _project(menus, market, *, strict, version, industries, queues, item_builder):
    if not isinstance(market, filings.Market) or type(strict) is not bool:
        raise ValueError("expected verified annual market and an explicit clock")
    market.verify()
    if market.proof["version"] != version:
        raise ValueError("wrong issuer profile")
    pool, cache, output, checks = set(), {}, {}, Counter()
    reasons = {q: Counter() for q in queues}
    if list(menus) != sorted(set(menus)):
        raise ValueError("wrong order of annual stock decisions")
    for day, menu in menus.items():
        admitted = {
            q: [p.symbol for p in menu.close[q] if p.industry in industries]
            for q in reasons
        }
        pool.update(*admitted.values())
        if menu.day != day or not pool <= menu.close.trends.keys():
            raise ValueError("disclosure pool not observable in current watch")
        states, current = {}, {}
        for symbol in sorted(pool):
            status, record = market.status(symbol, day, strict=strict)
            if record is not None:
                i = record.batch_id
                if i not in cache:
                    cache[i] = item_builder(record)
                item = cache[i]
                if item.symbol != symbol or item.day >= day:
                    raise ValueError("unmatched original or future information")
                current[symbol] = item
                if not item.level:
                    status = "missing_current_field"
            checks[status] += 1
            states[symbol] = status
        output[day] = MappingProxyType(current)
        for q, names in admitted.items():
            reasons[q].update(states[s] for s in names)
    facts = dict(
        strict=strict, watch=dict(sorted(checks.items())), symbols=len(pool), documents=len(cache),
        shortlisted={q: dict(sorted(v.items())) for q, v in reasons.items()},
    )
    return MappingProxyType(output), facts


def prepare(menus, base_rules, market):
    scope_keys = scope.read(SCOPE)
    panel = base_rules["panel"]
    if (
        tuple(sorted(market.directory)) != scope_keys
        or not notices.valid_screen(market.proof)
        or market.proof["directory"]["selection"] != notices.SCREENED_DIRECTORY
        or scope.encode(scope.witness(menus, panel)) != scope.FILE.read_bytes()
        or market.proof["version"] != filings.VERSION
        or market.proof["stock_years"] != len(scope_keys)
        or market.proof["issues"].get("uncollected", 0)
    ):
        raise ValueError("changed disclosure population or incomplete document processing")
    strict, local = project(menus, market)
    if any(strict.values()):
        raise ValueError("new strict observations need their own predeclared evaluation")
    reports, coverage = project(menus, market, strict=False)
    augmented, proof = replay.prepare(menus, reports)
    if proof["ordinary_complete"] != {
        k: v.get("available", 0) for k, v in coverage["shortlisted"].items()
    }:
        raise ValueError("daily disclosure coverage changed while preparing accounts")
    source = dict(
        market.proof, shortlist_scope_sha256=SCOPE, local_clock=local,
        reconstructed=coverage, timing="close_after_announcement",
    )
    return augmented, replay.rules(base_rules, proof, source)
