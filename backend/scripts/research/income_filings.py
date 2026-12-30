"""Original annual-report comparisons for the eight-seat income portfolio."""

import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from types import MappingProxyType

from app.strategies.income_filings import Change
from scripts.research import (
    bank_stock_policy as bank,
    disclosed_stock_policy as ordinary,
    income_filing_entry as entry,
    income_filing_exit as exits,
    income_growth_switch as growth,
    lake_replay_audit as audit,
    replay_bank_stock as bank_replay,
    replay_disclosed_stock as ordinary_replay,
    replay_pure_stock as pure,
)

ARMS = (*entry.ARMS, *exits.ARMS)
PAIRS = (
    (entry.ORDINARY, entry.ORDINARY_CONTROL),
    (entry.BANK, entry.BANK_CONTROL),
    (exits.ORDINARY, exits.ORDINARY_CONTROL),
    (exits.BANK, exits.BANK_CONTROL),
)
PINS = {
    "ordinary": {
        "filing_sha256": "3d125dd0290a05bd2996d1da0db21fe570c8f523dea917cacbbf2073405338c1",
        "disclosures_sha256": "eed63c641541397bfb7c1a84bed12a163a78b949c8e643667d4e4fcde6eaecdf",
    },
    "bank": {
        "filing_sha256": "376ee985c3bf03bdacbb40ba38242896c9200d7f33093a27d12740c0e985a085",
        "disclosures_sha256": "ba0d1c2bbcf99cf2bcf20bb209c31af1723d77b7f41c31d817bd613730814cd6",
    },
}
digest = audit.base.digest


@dataclass(frozen=True, slots=True)
class Menu(pure.Menu):
    filings: Mapping[str, Change]


def policy(name):
    if name in growth.ARMS:
        return growth.policy(name)
    return entry.policy(name) if name in entry.ARMS else exits.policy(name)


def change(item):
    """Keep both comparative columns on the same verified observation."""
    if not isinstance(item, (ordinary.Observation, bank.Observation)):
        raise TypeError("expected an annual observation")
    if not item.level:
        return None
    args = item.symbol, item.day, item.year, item.batch_id, item.sha256
    profit = item.parent_holder_net_profit
    if isinstance(item, bank.Observation):
        prior = item.prior_parent_holder_net_profit
        if min(profit, prior) <= 0:
            return None
        return Change(
            *args,
            "bank",
            profit,
            prior,
            npl_pct=item.npl_ratio,
            prior_npl_pct=item.prior_npl_ratio,
        )
    previous = item.prior.get(item.year - 1, {})
    prior, cash, before = (
        previous.get(ordinary.PARENT),
        item.act_cash_flow_net,
        previous.get(ordinary.CASH),
    )
    if prior is None or before is None or min(profit, prior, cash, before) <= 0:
        return None
    return Change(*args, "ordinary", profit, prior, cash, before)


def _pinned(sector, config):
    for key, field in (
        ("filing_sha256", "filing_provenance"),
        ("disclosures_sha256", "disclosures"),
    ):
        if config[key] != PINS[sector][key] or digest(config[field]) != config[key]:
            raise ValueError(f"different {sector} annual {field}")


def inputs(menus, *, markets=None):
    """Use the same issuer population, revision exclusions and announcement clock as before."""
    from scripts.ingest import annual_issuer_market as issuer, cninfo_annual_market as notices
    from scripts.research import bank_stock_market as banks, disclosed_stock_market as firms

    if markets is None:
        annual = notices.screened(issuer.load(firms.scope.read(firms.SCOPE))[0])
        lenders = banks.load()[0]
    else:
        annual, lenders = markets
    rules = audit.base.archives._open(*audit.SEALED)["rules"]
    result = []
    for sector, source, market in (("ordinary", firms, annual), ("bank", banks, lenders)):
        market.verify()
        augmented, config = source.prepare(menus, rules, market)
        _pinned(sector, config)
        result.append(augmented)
    return tuple(result)


def _project(menus, firms, lenders):
    for sector, panel, replay in (
        ("ordinary", firms, ordinary_replay),
        ("bank", lenders, bank_replay),
    ):
        if list(panel) != list(menus) or any(
            panel[d].close is not m.close for d, m in menus.items()
        ):
            raise ValueError(f"unaligned {sector} price menu")
        if digest(replay.evidence(panel)) != PINS[sector]["disclosures_sha256"]:
            raise ValueError(f"changed {sector} daily filings")
    cache, result = {}, {}
    for day, menu in menus.items():
        changes = {}
        for panel in (firms, lenders):
            for symbol, item in panel[day].reports.items():
                key = type(item), symbol, item.year, item.batch_id
                if key not in cache:
                    cache[key] = change(item)
                comparison = cache[key]
                if comparison is not None:
                    if symbol in changes:
                        raise ValueError("conflicting bank and ordinary filings")
                    changes[symbol] = comparison
        result[day] = Menu(day, menu.old, menu.close, menu.previous, MappingProxyType(changes))
    return MappingProxyType(result)


def _contract():
    return dict(
        version="income_annual_weakness_v1",
        research_only=True,
        pit_verified=False,
        automatic_promotion=False,
        timing="close_after_announcement",
        sources=PINS,
    )


def _summary(menus):
    if not menus or list(menus) != sorted(menus):
        raise ValueError("invalid annual calendar")
    documents, daily = {}, []
    counts = {s: Counter() for s in PINS}
    comparable, weak = ({s: set() for s in PINS} for _ in range(2))
    for day, menu in menus.items():
        if (
            not isinstance(menu, Menu)
            or menu.day != day
            or not isinstance(menu.filings, MappingProxyType)
        ):
            raise ValueError("misaligned or mutable annual menu")
        ids = []
        for symbol, item in sorted(menu.filings.items()):
            if not isinstance(item, Change) or not entry._usable(item, symbol, day, item.sector):
                raise ValueError("invalid annual observation")
            key = item.sector, symbol, item.year
            if documents.setdefault(key, item) != item:
                raise ValueError("multiple editions of an annual comparison")
            ids.append(key)
        daily.append((day, ids))
        queue = menu.close["income"]
        for sector, industries in (("ordinary", ordinary.ORDINARY), ("bank", bank.BANKS)):
            view = entry.screen(menu, sector)
            if view.invalid or len(view.main) != len(view.control):
                raise ValueError("inconsistent annual comparisons")
            counts[sector].update(
                eligible=view.valid + view.missing,
                comparable=view.valid,
                profit_down=view.profit_down,
                confirmed=len(queue) - len(view.main),
                changed_days=int(view.main != view.control),
            )
            for pick in queue:
                item = menu.filings.get(pick.symbol)
                if pick.industry in industries and item is not None:
                    key = item.symbol, item.year
                    comparable[sector].add(key)
                    if item.confirmed:
                        weak[sector].add(key)
    for s, row in counts.items():
        row.update(comparable_years=len(comparable[s]), confirmed_years=len(weak[s]))
    proof = dict(
        **_contract(),
        sessions=len(menus),
        counts={s: dict(row) for s, row in counts.items()},
        documents_sha256=digest([asdict(documents[k]) for k in sorted(documents)]),
        daily_sha256=digest(daily),
    )
    return dict(proof, proof_sha256=digest(proof))


def validate_proof(proof):
    """Keep a compact reconstruction receipt, including sectors without triggers."""
    try:
        n, counts = proof["sessions"], proof["counts"]
        if (
            any(proof[k] != v for k, v in _contract().items())
            or n != audit.study.venue.SAMPLE
            or counts.keys() != PINS.keys()
            or any(
                not re.fullmatch("[0-9a-f]{64}", proof[k])
                for k in ("daily_sha256", "documents_sha256")
            )
            or proof["proof_sha256"]
            != digest({k: v for k, v in proof.items() if k != "proof_sha256"})
        ):
            raise ValueError("different annual comparison contract")
        for row in counts.values():
            if (
                any(type(v) is not int or v < 0 for v in row.values())
                or not row["confirmed"]
                <= row["profit_down"]
                <= row["comparable"]
                <= row["eligible"]
                <= 16 * n
                or not row["confirmed_years"] <= row["comparable_years"] <= row["comparable"]
                or row["confirmed_years"] > row["confirmed"]
                or row["changed_days"] > min(n, row["confirmed"])
            ):
                raise ValueError("inconsistent annual coverage")
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("malformed annual comparison proof") from exc


def verify(menus, proof):
    validate_proof(proof)
    if _summary(menus) != proof:
        raise ValueError("changed annual comparisons")


def combine(menus, firms, lenders):
    joint = _project(menus, firms, lenders)
    proof = _summary(joint)
    validate_proof(proof)
    return joint, proof
