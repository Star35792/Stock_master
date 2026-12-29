"""Isolated, three-issue non-subscription checks for a sealed single-tariff policy run."""

import json
import re
from collections import Counter
from copy import deepcopy
from dataclasses import asdict
from datetime import date
from decimal import ROUND_HALF_EVEN, Inexact, localcontext
from itertools import groupby

from scripts.research import (
    compare_mixed_pairs as compare,
    mixed_policy_panel as panel,
    replay_mixed_breadth_rights as archive,
    replay_mixed_declined_rights as replay,
)

VERSION = "mixed_policy_non_subscription_v1"
first, issuer, digest = replay.first, replay.issuer, replay.digest
FLAGS = dict(
    research_only=True, ex_post=True, pit_verified=False, tradability_verified=False,
    survivorship_bias_resolved=False,
)
KEYS = ("name", "interval", "offset", "supplemental", "stress", "first_signal")
REASONS = {f"unsupported held action for {s} on {d}": s for s, d in issuer.ACTIONS}
SHA = re.compile("[0-9a-f]{64}")


def _encoded(value):
    return json.loads(json.dumps(value, default=str, allow_nan=False))


def _tariffs(label):
    if label not in ("legacy", "huaxin"):
        raise ValueError("unsupported mixed policy tariff")
    return first.orders.HUAXIN if label == "huaxin" else first.orders.TARIFFS


def _contract(original, days, rules, version, names, body):
    first.verify_plan()
    expected = dict(
        version=version, plan=rules["plan"], rules=rules, names=names, **FLAGS,
        fill_version=first.orders.VERSION, book_version=first.ledger.VERSION,
        metrics=first.ledger.metrics.VERSION, pairs_version=first.pairs.VERSION,
        intervals=first.pairs.INTERVALS, offsets=first.pairs.OFFSETS, capital=first.ledger.INITIAL,
        costs=[m.contract() for m in _tariffs(rules["tariff"])],
        data=original["data"], issuer=original["issuer"],
    )
    if (
        not isinstance(names, tuple) or not isinstance(version, str) or not version.strip()
        or not isinstance(rules["plan"], str) or not rules["plan"].strip()
        or digest(rules["panel"]) != rules["panel_sha256"]
        or archive._canonical(original) != body
        or digest(expected) != digest({k: original[k] for k in expected})
        or original.get("automatic_promotion", False) is not False or "non_subscription" in original
        or original["issuer"]["sha256"] != first.PRICE_PROOF
        or len(days) != replay.venue.SAMPLE or sorted(set(days)) != days
        or digest(days) != original["data"]["common_calendar"]
    ):
        raise ValueError("changed policy archive, tariff, rules or common sessions")
    return digest(expected)


def _live(original, h, closes, book, expected_rules, days):
    distribution = first.distribution.load_distribution()
    if (
        h.days[-len(days):] != days or digest(h.proof) != digest(original["data"])
        or h.funds.sha256 != h.proof["funds"]
        or digest(asdict(distribution)) != digest(original["issuer"])
        or book.tariffs != _tariffs(expected_rules["tariff"])
        or not callable(getattr(book, "rights_prefix", None))
        or digest(panel.evidence(days, closes)) != expected_rules["panel_sha256"]
    ):
        raise ValueError("unmatched market, issuer, account class or policy closes")
    proofs = issuer.load_rights()
    replay.rights._checked(proofs)
    return distribution, proofs


def _offline(raw):
    """Reconstruct the three validated observations using just their archived receipts."""
    proofs = {}
    for issue, entry in zip(sorted(issuer.ISSUES, key=lambda i: i.key), raw, strict=True):
        receipts = tuple(issuer.Receipt(**r) for r in entry["receipts"])
        item = issuer._proof(issuer._rows(issue, receipts, entry["controls_sha256"]))
        if digest(asdict(item)) != digest(entry):
            raise ValueError("changed issue or receipt")
        proofs[issue.key] = item
    replay.rights._checked(proofs)
    return proofs


def _periods(days):
    spans = []
    for year, part in groupby(days, key=lambda d: d.year):
        chunk = list(part)
        spans.append((year, str(chunk[0]), str(chunk[-1]), len(chunk)))
    return spans


def _balance(row, spans, sessions):
    num = first.pairs._number
    with localcontext(prec=256) as ctx:
        ctx.traps[Inexact] = True
        result = first.pairs._outcome(row)
        compare._returns(row, result, spans, sessions)
        if isinstance(result, str):
            if any(k in row for k in (
                "total", "sharpe", "drawdown", "observations", "stock_pnl", "fund_pnl", "friction",
            )):
                raise ValueError("partial metrics on a blocked path")
            return
        fees = [num(row["fees"][k]) for k in first.ledger.FEES]
        if (
            num(row["final"])-first.ledger.INITIAL != num(row["stock_pnl"])+num(row["fund_pnl"])
            or min(fees) < 0 or sum(fees) != num(row["friction"])
            or row["fees"].keys() != set(first.ledger.FEES)
        ):
            raise ValueError("unreconciled net contributions or fees")


def _targets(original, days, names):
    windows = [original["continuous"], *original["windows"]]
    totals = Counter(
        (w, REASONS[r["blocked"]]) for w, win in enumerate(windows) for r in win["accounts"]
        if r.get("blocked") in REASONS
    )
    groups = replay._targets(original, days, names=names, expected=totals)
    for w, win in enumerate(windows):
        summary = first.pairs.describe(win["accounts"], names=names)
        if any(digest(win[k]) != digest(summary[k]) for k in ("groups", "blocks", "pairs")):
            raise ValueError("inconsistent original window summaries")
        ds = days[(w-1)*first.BLOCK:w*first.BLOCK] if w else days
        spans = _periods(ds)
        for row in win["accounts"]:
            _balance(row, spans, len(ds))
    return groups


def _declines(link, ds, key, proofs):
    original, outcome = link["original"], link["outcome"]
    ages = link["ages"]
    end = outcome.get("completed_closes", len(ds))
    if (
        not ages or any(type(i) is not int or not 0 < i < end for i in ages)
        or sorted(set(ages)) != ages or ages[0] != original["completed_closes"]
        or "blocked" not in outcome and (
            type(outcome["declined"]) is not int or outcome["declined"] != len(ages)
        )
    ):
        raise ValueError("changed decline or affected-day count")
    for j, (age, note) in enumerate(zip(ages, link["verified_declines"], strict=True)):
        k = note["symbol"], ds[age]
        if k not in proofs or not j and k != key:
            raise ValueError("unreviewed issue or changed first interruption")
        p = proofs[k]
        expected = dict(
            kind="verified_non_subscription", symbol=p.symbol, held=note["held"], day=p.ex_date,
            record_date=p.record_date, payment_start=p.payment_start, payment_end=p.payment_end,
            clearing_date=p.clearing_date, ratio=p.ratio, price=p.price, added=0, cash_effect="0",
            action_id=p.action[0], market_sha256=p.sha256,
        )
        if (
            type(note["held"]) is not int or note["held"] <= 0 or digest(note) != digest(expected)
            or tuple(ds[age-7:age]) != (p.record_date, *p.suspended_days)
        ):
            raise ValueError("unverified entitlement, terms or cash effect")


def _validate_rows(groups, rows, proofs):
    targets = [(w, *args) for w, group in enumerate(groups) for args in group]
    for (w, ds, _, key, source), link in zip(targets, rows, strict=True):
        outcome = link["outcome"]
        if (
            type(link["window"]) is not int or link["window"] != w
            or digest(source) != digest(link["original"])
            or digest([outcome[k] for k in KEYS]) != digest([source[k] for k in KEYS])
            or not SHA.fullmatch(link.get("prefix_sha256") or "")
            or "blocked" not in outcome and any(
                not SHA.fullmatch(outcome.get(k) or "") for k in (
                    "equity_sha256", "fills_sha256", "orders_sha256",
                    "execution_sha256", "holdings_sha256",
                )
            )
        ):
            raise ValueError("different strict target, outcome identity or prefix")
        _balance(outcome, _periods(ds), len(ds))
        _declines(link, ds, key, proofs)


def _batches(original, days, batches, affected):
    # Carried holdings can change the observed universe only after the initial batch.
    pos = 0
    prior = original["batches"]
    if not affected and batches:
        raise ValueError("unexpected replay for empty rights cohort")
    for a, b in zip(prior, batches if affected else prior, strict=True):
        n = a["sessions"]
        if type(n) is not int or n <= 0 or pos+n > len(days):
            raise ValueError("invalid batch size")
        clock = (str(days[pos]), str(days[pos+n-1]), n)
        if (
            any((v["start"], v["end"], v["sessions"]) != clock for v in (a, b))
            or (not pos or a["stock_universe"] == b["stock_universe"]) and digest(a) != digest(b)
        ):
            raise ValueError("changed batches for an identical observation universe")
        pos += n
    if pos != len(days):
        raise ValueError("incomplete batch calendar")


def _report(original, days, groups, proofs, batches, rows, body, contract):
    _validate_rows(groups, rows, proofs)
    _batches(original, days, batches, bool(rows))
    targets = [dict(window=r["window"], original=r["original"]) for r in rows]
    reasons = Counter(r["outcome"]["blocked"] for r in rows if "blocked" in r["outcome"])
    events = Counter(v["symbol"] for r in rows for v in r["verified_declines"])
    counts = dict(
        by_window=[len(group) for group in groups],
        by_symbol=dict(Counter(REASONS[r["original"]["blocked"]] for r in rows)),
        by_name=dict(Counter(r["original"]["name"] for r in rows)),
    )
    return dict(
        version=VERSION, source_version=original["version"], plan=original["plan"],
        tariff=original["rules"]["tariff"], settlement=replay.rights.VERSION,
        **FLAGS, automatic_promotion=False, calendar=list(map(str, days)),
        source_sha256=body, contract_sha256=contract, targets_sha256=digest(targets),
        rights=[_encoded(asdict(proofs[k])) for k in sorted(proofs)],
        batches=batches, batches_sha256=digest(batches),
        prior_batches_sha256=digest(original["batches"]),
        affected=len(rows), completed=len(rows)-reasons.total(), changed_blocked=reasons.total(),
        counts=counts, blocked_reasons=dict(reasons), verified_declines=events.total(),
        declines_by_symbol=dict(events), rows_sha256=digest(rows), rows=rows,
    )


def recover(
    original, h, closes, *, book, queues, expected_rules, version, names, body, progress=None,
):
    """Verify the sealed JSON and replay only exact first strict interruptions.

    The caller authenticates the history release on both sides of this operation. The
    twin books compare their own policy state via rights_prefix before every first issue.
    """
    days = h.days[-replay.venue.SAMPLE:]
    with localcontext(prec=28, rounding=ROUND_HALF_EVEN):
        contract = _contract(original, days, expected_rules, version, names, body)
        groups = _targets(original, days, names)
        distribution, proofs = _live(original, h, closes, book, expected_rules, days)
        rows, batches = [], []
        if any(groups):
            rows, batches = replay._replay(
                h, groups, distribution, proofs, original["batches"], progress,
                names=names, book_class=book, extra_stocks=closes, queues=queues,
            )
        if (
            (distribution, proofs) != _live(original, h, closes, book, expected_rules, days)
            or _contract(original, days, expected_rules, version, names, body) != contract
        ):
            raise ValueError("changed policy evidence during replay")
    return _report(
        original, days, groups, proofs, _encoded(batches), _encoded(rows), body, contract,
    )


def apply(original, sidecar):
    """Build a derived in-memory scenario from two authenticated archives. No trace synthesis."""
    days = [date.fromisoformat(stamp) for stamp in sidecar["calendar"]]
    body = sidecar["source_sha256"]
    names = tuple(original["names"])
    contract = _contract(original, days, original["rules"], sidecar["source_version"], names, body)
    groups = _targets(original, days, names)
    checked = _report(
        original, days, groups, _offline(sidecar["rights"]),
        sidecar["batches"], sidecar["rows"], body, contract,
    )
    if digest(checked) != digest(sidecar):
        raise ValueError("changed rights receipt, counts or path digest")

    derived = deepcopy(original)
    windows = [derived["continuous"], *derived["windows"]]
    changes = {
        (link["window"], digest(link["original"])): link["outcome"] for link in sidecar["rows"]
    }
    if len(changes) != sidecar["affected"]:
        raise ValueError("duplicate rights replacement")
    for w, win in enumerate(windows):
        rows = win["accounts"]
        if not groups[w]:
            continue
        for i, row in enumerate(rows):
            if row.get("blocked") in REASONS:
                rows[i] = deepcopy(changes.pop((w, digest(row))))
        summary = first.pairs.describe(rows, names=names)
        win.update({k: _encoded(summary[k]) for k in ("groups", "blocks", "pairs")})
    if changes:
        raise ValueError("unapplied rights row")
    derived.update(
        automatic_promotion=False,
        non_subscription=dict(
            version=VERSION, source_sha256=body, rows_sha256=sidecar["rows_sha256"],
            affected=sidecar["affected"], completed=sidecar["completed"],
        ),
    )
    return derived
