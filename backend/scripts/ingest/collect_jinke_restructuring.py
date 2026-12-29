"""Reconcile Jinke's implementation and resumption notices. Only --collect appends raw."""

import argparse
import base64
import json
from datetime import UTC, datetime
from hashlib import sha256
from itertools import batched
from time import sleep

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.data_sources import issuer_filing, jinke_restructuring as source
from app.models.raw import ImportBatch
from scripts.ingest import (
    annual_evidence as store,
    annual_issuer_market as im,
    collect_annual_evidence as archive,
)

KIND = store.JINKE
# Frozen original receipts 38225 and 38226, including the reviewed facts and their page citations.
PROOF_SHA256 = "db5fe17719b7efb37e5d392420fc4ded557810d2f15d3ed5593dbb1688299f7b"


def _requests():
    return {
        role: store.Request("szse", "jinke_restructuring", dict(
            symbol=source.SYMBOL, issuer=source.ISSUER, role=role, announced=edition.day,
            article=edition.article, url=edition.url, title=edition.title, number=edition.number,
            research_only=True,
        ), KIND) for role, edition in source.EDITIONS.items()
    }


def _read():
    with im._guard(), store.control() as con, Session(bind=con) as db:
        names = store.universe(db)
        ids = tuple(db.scalars(select(ImportBatch.id).where(ImportBatch.dataset == KIND)))
        if len(ids) > store._rules(KIND)[2]:
            raise ValueError("unexpected Jinke batch count")
        reports = {}
        for group in batched(ids, store._batch_size(KIND), strict=False):
            reports.update(store._captures(db, group, dataset=KIND))
    return names, reports


def _stored(names, reports):
    if store.digest(names) != archive.UNIVERSE or source.SYMBOL not in names:
        raise ValueError("changed main-board population")
    found, failures, used = {}, {}, 0
    plans = _requests()
    # One historical refusal, retained as evidence. Never contact this route again.
    plan = plans["plan"]
    refused = store.Request("cninfo", plan.kind, dict(
        plan.params, url="https://static.cninfo.com.cn/finalpage/2025-09-09/1224645547.PDF",
    ), KIND)
    for batch, receipt in reports.items():
        role = receipt.request.params.get("role")
        expected = plans.get(role)
        if receipt.error == "http_555" and receipt.request == refused:
            expected = refused
        if (
            expected is None or receipt.request != expected or receipt.request.key != expected.key
        ):
            raise ValueError("unrecognized Jinke receipt")
        packet = receipt.packet()
        if receipt.observed.astimezone(store.SH).date().isoformat() < source.EDITIONS[role].day:
            raise ValueError("received before published date")
        used += packet["bytes"]
        if receipt.error:
            failures[batch] = {"source": expected.source, "role": role, "reason": receipt.error}
        elif packet["pdf_sha256"] != source.EDITIONS[role].digest:
            raise ValueError("unreviewed Jinke notice version")
        elif role in found:
            raise ValueError("competing Jinke notice versions")
        else:
            found[role] = batch
    _, _, limit, capacity = store._rules(KIND)
    if len(reports) > limit or used > capacity:
        raise ValueError("Jinke raw budget exceeded")
    return found, failures, used


def validate(proof):
    """Check the exact JSON proof of this pair of reviewed batches, without database access."""
    try:
        raw = json.dumps(
            proof, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"),
        ).encode()
        if (
            type(proof) is not dict or json.loads(raw) != proof
            or sha256(raw).hexdigest() != PROOF_SHA256
        ):
            raise ValueError("unverified Jinke proof")
    except (TypeError, RecursionError, OverflowError):
        raise ValueError("unverified Jinke proof") from None


def _proof(editions, bodies):
    result = source.verify(**bodies)
    return dict(
        symbol=source.SYMBOL, research_only=True, pit_verified=False, strategy_input=False,
        plan=dict(**editions["plan"], **result["plan"]),
        execution=dict(**editions["resumption"], **result["execution"]),
    )


def load():
    names, reports = _read()
    found, failures, used = _stored(names, reports)
    editions, bodies = {}, {}
    for role, batch in sorted(found.items()):
        receipt = reports[batch]
        packet = receipt.packet()
        bodies[role] = base64.b64decode(receipt.raw, validate=True)
        source.verify_payload(bodies[role], role)
        editions[role] = dict(
            **receipt.request.params, source=receipt.request.source, batch=batch,
            received=receipt.observed.isoformat(),
            pdf_sha256=packet["pdf_sha256"], pdf_bytes=packet["pdf_bytes"],
        )
    complete = found.keys() == source.EDITIONS.keys()
    proof = _proof(editions, bodies) if complete else None
    if proof is not None:
        validate(proof)
    return dict(
        research_only=True, diagnostic_only=True, strategy_input=False, pit_verified=False,
        automatic_promotion=False, complete=complete, editions=editions, failures=failures,
        base64_bytes=used, evidence_sha256=store.digest(editions), proof=proof,
        proof_sha256=store.digest(proof) if complete else None,
    )


def collect(*, persist=False):
    if not persist:
        return load()
    names, reports = _read()
    found, failures, used = _stored(names, reports)
    plans = _requests()
    pending = [role for role in plans if role not in found]
    _, _, limit, capacity = store._rules(KIND)
    if (
        len(reports) + len(pending) > limit
        or used + len(pending) * 4 * ((source.MAX_BYTES + 2) // 3) > capacity
    ):
        raise ValueError("insufficient Jinke raw budget")
    if pending and any(
        f["source"] == "szse" and (
            f["reason"].startswith("http_") or f["reason"] in {"rate_limited", "non_pdf"}
        )
        for f in failures.values()
    ):
        raise ValueError("SZSE request refused or throttled")
    group = []
    for role in pending:
        sleep(1.5)
        try:
            raw = base64.b64encode(source.fetch(role)).decode("ascii")
        except issuer_filing.FilingError as exc:
            group.append(store.Capture(plans[role], datetime.now(UTC), "", 0, exc.reason))
            break
        group.append(store.Capture(plans[role], datetime.now(UTC), raw, 1))
    if group:
        archive._save(group, names)
    return load()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect", action="store_true")
    output = collect(persist=parser.parse_args().collect)
    print(json.dumps(output, default=str, ensure_ascii=False))
    if not output["complete"]:
        raise SystemExit(1)
