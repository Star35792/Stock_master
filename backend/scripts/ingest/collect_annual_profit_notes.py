"""Verify the three FY25 profit disputes against the original CNINFO statements.

The default is offline. Only --collect can request PDFs and append raw evidence.
"""

import argparse
import base64
import json
from dataclasses import asdict
from datetime import UTC, datetime
from itertools import batched
from time import sleep

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.data_sources import annual_profit_notes as source, cninfo_annual as cn, issuer_filing
from app.models.raw import ImportBatch
from scripts.ingest import (
    annual_evidence as store,
    annual_issuer_market as im,
    collect_annual_evidence as archive,
    collect_cninfo_annual as catalogue,
)

KIND = store.PROFIT_NOTES


def _read():
    """Read only this catalogue slice and the bounded PDF batches, under one short lock."""
    with im._guard(), store.control() as con, Session(bind=con) as db:
        names = store.universe(db)
        indices = dict(store._captures(db, dataset=store.CN_DIRECTORY))
        symbol = ImportBatch.request_params["request"]["symbol"].as_string()
        ids = tuple(db.scalars(select(ImportBatch.id).where(
            ImportBatch.dataset == store.CN_REPORTS, ImportBatch.status == "success",
            symbol.in_(tuple(source.EDITIONS)),
        )))
        if not 1 <= len(ids) <= 4 * len(source.EDITIONS):
            raise ValueError("unexpected issuer catalogue size")
        pages = dict(store._captures(db, ids, dataset=store.CN_REPORTS))
        batches = tuple(db.scalars(select(ImportBatch.id).where(ImportBatch.dataset == KIND)))
        if len(batches) > store._rules(KIND)[2]:
            raise ValueError("unexpected profit-note batch count")
        reports = {}
        for group in batched(batches, store._batch_size(KIND), strict=False):
            reports.update(store._captures(db, group, dataset=KIND))
    return names, indices, pages, reports


def _requests(names, indices, pages):
    if store.digest(names) != archive.UNIVERSE or not set(source.EDITIONS) <= set(names):
        raise ValueError("changed annual security population")
    success = [(i, c) for i, c in indices.items() if not c.error]
    if len(success) != 1 or any(c.request != catalogue.INDEX for c in indices.values()):
        raise ValueError("missing or competing CNINFO issuer index")
    index, master = success[0]
    records = cn.codes(master.raw)
    if master.count != len(records):
        raise ValueError("unexpected issuer index count")
    plans = {}
    for symbol, edition in source.EDITIONS.items():
        org = cn.issuer(records, symbol)
        history = [(i, c) for i, c in pages.items() if c.request.params["symbol"] == symbol]
        if not org or not history or any(c.error for _, c in history):
            raise ValueError("unverified CNINFO filing history")
        size, blocks = catalogue._plan(symbol, org, index, history)
        rows = cn.complete(
            (blocks[k][1].raw for k in sorted(blocks)), symbol, org, page_size=size,
        )
        hits = [
            (r, blocks[i // size + 1][0]) for i, r in enumerate(rows)
            if r.year == source.YEAR and r.kind == "full"
        ]
        if len(hits) != 1:
            raise ValueError("expected one original annual report")
        report, batch = hits[0]
        if (
            batch != edition.catalogue or report.day.isoformat() != edition.day
            or report.article != edition.article or report.url != edition.url
            or any(row.year == source.YEAR and row.kind == "revision" and row.day <= report.day
                   for row in rows)
        ):
            raise ValueError("wrong date, article, or annual report edition")
        plans[symbol] = store.Request("cninfo", "consolidated_profit_statement", dict(
            symbol=symbol, fiscal_year=source.YEAR, announced=edition.day,
            article=report.article, title=report.title, url=report.url, org=org,
            catalogue_batch=batch, catalogue_sha256=pages[batch].packet()["response_sha256"],
            index_batch=index, index_sha256=master.packet()["response_sha256"],
            research_only=True,
        ), KIND)
    return plans


def _stored(plans, reports):
    found, failures, used = {}, {}, 0
    for batch, receipt in reports.items():
        symbol = receipt.request.params["symbol"]
        if (
            symbol not in plans or receipt.request != plans[symbol]
            or receipt.request.key != plans[symbol].key
        ):
            raise ValueError("unrecognized profit-note receipt")
        if receipt.observed.astimezone(store.SH).date().isoformat() < source.EDITIONS[symbol].day:
            raise ValueError("received before published date")
        used += receipt.packet()["bytes"]
        if receipt.error:
            failures[batch] = {"symbol": symbol, "reason": receipt.error}
        elif symbol in found:
            raise ValueError("competing annual report versions")
        else:
            found[symbol] = batch
    _, _, limit, capacity = store._rules(KIND)
    if len(reports) > limit or used > capacity:
        raise ValueError("profit-note raw budget exceeded")
    return found, failures, used


def load(*, verify_tables=False):
    names, indices, pages, reports = _read()
    plans = _requests(names, indices, pages)
    found, failures, used = _stored(plans, reports)
    complete = plans.keys() == found.keys()
    if verify_tables and not complete:
        raise ValueError("missing consolidated profit statement")
    checked = {}
    for symbol, batch in sorted(found.items()):
        receipt = reports[batch]
        payload = base64.b64decode(receipt.raw, validate=True)
        source.verify_payload(payload, symbol)
        checked[symbol] = dict(
            **receipt.request.params, batch=batch, bytes=len(payload),
            pdf_sha256=receipt.packet()["pdf_sha256"], received=receipt.observed.isoformat(),
        )
        if verify_tables:
            checked[symbol]["table"] = asdict(source.verify(payload, symbol))
    return dict(
        research_only=True, diagnostic_only=True, strategy_input=False, pit_verified=False,
        automatic_promotion=False, complete=complete, editions=checked, failures=failures,
        base64_bytes=used, evidence_sha256=store.digest(checked),
    )


def collect(*, persist=False):
    if not persist:
        return load()
    names, indices, pages, reports = _read()
    plans = _requests(names, indices, pages)
    found, failures, used = _stored(plans, reports)
    pending = sorted(plans.keys() - found.keys())
    _, _, limit, capacity = store._rules(KIND)
    if (
        len(reports) + len(pending) > limit
        or used + len(pending) * 4 * ((source.MAX_BYTES + 2) // 3) > capacity
    ):
        raise ValueError("profit notes exceed remaining budget")
    if pending and any(
        f["reason"] in ("http_401", "http_403", "http_429", "http_555") for f in failures.values()
    ):
        raise ValueError("CNINFO request refused or throttled")
    group = []
    for symbol in pending:
        sleep(1.5)
        try:
            raw = base64.b64encode(source.fetch(symbol)).decode("ascii")
        except issuer_filing.FilingError as exc:
            group.append(store.Capture(plans[symbol], datetime.now(UTC), "", 0, exc.reason))
            break
        group.append(store.Capture(plans[symbol], datetime.now(UTC), raw, 1))
    if group:
        archive._save(group, names)
    return load()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--collect", action="store_true")
    mode.add_argument("--verify-tables", action="store_true")
    args = parser.parse_args()
    output = load(verify_tables=True) if args.verify_tables else collect(persist=args.collect)
    print(json.dumps(output, default=str, ensure_ascii=False))
    if not output["complete"]:
        raise SystemExit(1)
