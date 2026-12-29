"""Diagnose the pinned GINCOME residuals without changing a reconciliation gate."""

import argparse
import json
from collections import Counter
from datetime import UTC, datetime
from decimal import Inexact, localcontext
from http.client import HTTPException
from itertools import batched
from time import sleep
from urllib.error import HTTPError

from app.data_sources import eastmoney_profit_attribution as api
from scripts.ingest import (
    annual_evidence as store,
    annual_issuer_market as im,
    collect_annual_evidence as archive,
    collect_annual_profit as dp,
)

BASELINE = "d6f5d86512526197a1da472bbce93912581c9916cfec734c1dc1c04739fafd25"


def request(symbol, year):
    return store.Request(
        "eastmoney", "profit_attribution", api.request_params(symbol, year), store.ATTRIBUTION,
    )


def _declined_query():
    # The first projection was rejected with vendor code 9501. Keep that
    # request and raw denial auditable, but never send its unsupported column.
    q = request(*api.DISCOVERY)
    columns = (*api.direct.COLUMNS, "NETPROFIT_OTHER", "NETPROFIT_BALANCE",
               "EFFECT_TP_OTHER", "EFFECT_TP_BALANCE", "EFFECT_NETPROFIT_OTHER",
               "EFFECT_NETPROFIT_BALANCE")
    return store.Request(
        q.source, q.kind, {**q.params, "columns": ",".join(columns)}, q.dataset,
    )


def _residuals(row):
    """Both are signed CNY amounts. No substitution for a missing operand."""
    def difference(total, first, second):
        values = row[total], row[first], row[second]
        if None in values:
            return None
        with localcontext() as ctx:
            ctx.prec = 64
            ctx.traps[Inexact] = True
            return values[0] - values[1] - values[2]

    return {
        "tax": difference("TOTAL_PROFIT", "INCOME_TAX", "NETPROFIT"),
        "attribution": difference("NETPROFIT", "PARENT_NETPROFIT", "MINORITY_INTEREST"),
    }


def _baseline(rows, proof):
    if (
        proof["dataset"] != store.GINCOME or proof["observations_sha256"] != BASELINE
        or proof["pages"] != 80 or proof["rows"] != len(rows)
        or proof["pit_verified"] is not False or proof["automatic_promotion"] is not False
        or proof["diagnostic_only"] is not True or proof.get("research_only") is not True
        or proof.get("keys_sha256") != store.digest(sorted(rows))
        or store.digest([(k, *rows[k]) for k in sorted(rows)]) != BASELINE
    ):
        raise ValueError("different frozen GINCOME evidence")
    selected = {}
    for key in api.SCOPE:
        batch, observed, row = rows[key]
        if (row["SECUCODE"], int(row["REPORT_DATE"][:4])) != key:
            raise ValueError("unexpected baseline identity")
        delta = _residuals(row)
        if None in delta.values() or not any(delta.values()):
            raise ValueError("unexpected baseline residual")
        selected[key] = batch, observed, row, delta
    return selected


def _capture(symbol, year):
    query = request(symbol, year)
    try:
        raw = api.fetch(symbol, year)
    except HTTPError as exc:
        return store.Capture(query, datetime.now(UTC), "", 0, f"http_{exc.code}")
    except (HTTPException, OSError, ValueError, RuntimeError):
        return store.Capture(query, datetime.now(UTC), "", 0, "transport_error")
    now = datetime.now(UTC)
    try:
        api.parse(raw, symbol, year)
    except (ValueError, KeyError, TypeError):
        return store.Capture(query, now, raw, 0, "rejected_data")
    return store.Capture(query, now, raw, 1)


def _stored():
    with im._guard():
        names, records = store.read(store.ATTRIBUTION)
    if store.digest(names) != archive.UNIVERSE:
        raise ValueError("different historic stock scope")
    allow = {request(*key).key: key for key in api.SCOPE}
    _, _, remaining, space = store._rules(store.ATTRIBUTION)
    prior, errors, error_bytes = {}, {}, 0
    for batch, receipt in records.items():
        key = allow.get(receipt.request.key)
        declined = receipt.error == "rejected_data" and receipt.request == _declined_query()
        if declined:
            body = json.loads(receipt.raw)
            if (
                body["code"] != 9501 or body["success"] is not False or body["result"] is not None
                or body["message"] != "EFFECT_TP_BALANCE返回字段不存在" or receipt.count != 0
            ):
                raise ValueError("different projection denial")
        elif key is None or receipt.request != request(*key):
            raise ValueError("unrecognized attribution request")
        size = receipt.packet()["bytes"]
        if size > api.MAX_BYTES:
            raise ValueError("oversized attribution receipt")
        remaining -= 1
        space -= size
        if receipt.error:
            errors[batch] = receipt.error
            error_bytes += size
        elif key in prior or receipt.count != 1:
            raise ValueError("duplicate or invalid attribution receipt")
        else:
            prior[key] = batch, receipt
    if remaining < 0 or space < 0:
        raise ValueError("attribution archive over capacity")
    return names, prior, errors, error_bytes, remaining, space


def _collect(names, keys, remaining, space):
    if len(keys) > remaining or len(keys) * api.MAX_BYTES > space:
        raise ValueError("insufficient attribution receipt capacity")
    # Keep a lock only for the short raw transactions, never across HTTP or sleep.
    for group in batched(keys, store.MAX_GROUP, strict=False):
        pending = []
        try:
            for key in group:
                sleep(1)
                receipt = _capture(*key)
                pending.append(receipt)
                if receipt.error:
                    raise RuntimeError(f"stopped at {key[0]} {key[1]} {receipt.error}")
        finally:
            if pending:
                archive._save(pending, names)


def _inspect(key, reference, record):
    direct_id, direct_date, original, delta = reference
    batch, receipt = record
    row, version = api.parse(receipt.raw, *key)
    # Outer API version identifies a response, not the filing. Match every
    # common identity, date and amount including explicit nulls on either side.
    changed = [f for f in api.direct.COLUMNS if row[f] != original[f]]
    extras = {f: row[f] for f in api.EXTRA}
    equal, opposite = {}, {}
    if not changed:
        for name, amount in delta.items():
            if amount:
                equal[name] = [field for field, value in extras.items() if value == amount]
                opposite[name] = [
                    field for field, value in extras.items() if value == amount.copy_negate()
                ]
    packet = receipt.packet()
    return dict(
        symbol=key[0], year=key[1], direct_batch=direct_id, original_observed=direct_date,
        batch=batch, observed=receipt.observed.astimezone(store.SH).date(),
        response_sha256=packet["response_sha256"], response_bytes=packet["bytes"],
        response_version=version, changed=changed, residuals=delta, fields=extras,
        equal=equal, opposite=opposite,
    )


def _diagnosis(cases):
    """A numeric match to a disclosed other amount is not a legal attribution."""
    matched, unresolved = [], []
    for case in cases:
        if case["changed"]:
            continue
        delta = case["residuals"]
        key = (case["symbol"], case["year"])
        if delta["attribution"] and "NETPROFIT_OTHER" in case["equal"]["attribution"]:
            matched.append(key)
        if delta["tax"] or delta["attribution"] and key not in matched:
            unresolved.append(key)
    return dict(
        other_equals_attribution=matched,
        unresolved=unresolved,
        changed_versions=[(c["symbol"], c["year"]) for c in cases if c["changed"]],
    )


def _audit(references, *, persist):
    names, prior, errors, error_bytes, remaining, space = _stored()
    missing = [key for key in api.SCOPE if key not in prior]
    if missing and persist:
        _collect(names, missing, remaining, space)
        # Require full raw read-back through a fresh transaction before reporting.
        return _audit(references, persist=False)
    if missing:
        raise ValueError(f"missing attribution receipts: {len(missing)}")
    cases = [_inspect(key, references[key], prior[key]) for key in api.SCOPE]
    comparable = [case for case in cases if not case["changed"]]
    counts = Counter(
        name for case in comparable for name, value in case["residuals"].items() if value
    )
    total = sum(c["response_bytes"] for c in cases)
    return dict(
        version="annual_attribution_audit_v1", dataset=store.ATTRIBUTION,
        diagnostic_only=True, research_only=True, automatic_promotion=False, pit_verified=False,
        independent_source=False, baseline=BASELINE, planned=len(api.SCOPE), rows=len(cases),
        comparable=len(comparable), errors=errors, residuals=dict(counts),
        bytes=total, raw_receipts=len(cases) + len(errors), raw_bytes=total + error_bytes,
        unavailable=["EFFECT_TP_BALANCE"],
        non_null={f: sum(c["fields"][f] is not None for c in comparable) for f in api.EXTRA},
        nonzero={f: sum(c["fields"][f] not in (None, 0) for c in comparable) for f in api.EXTRA},
        diagnosis=_diagnosis(cases),
        observations_sha256=store.digest(cases), cases=cases,
    )


def load(*, persist=False):
    """Offline by default. No market write, restatement or fill."""
    return _audit(_baseline(*dp.load()), persist=persist)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect", action="store_true")
    print(json.dumps(load(persist=parser.parse_args().collect), default=str, ensure_ascii=False))
