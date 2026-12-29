"""Bounded public filing catalogue. Research-only vendor checks never populate a strategy."""

import argparse
import json
from collections import Counter, defaultdict
from datetime import UTC, datetime
from time import sleep

import httpx

from app.data_sources import cninfo_annual as src
from scripts.ingest import (
    annual_evidence as store,
    annual_issuer_market as market,
    collect_annual_evidence as archive,
    collect_baostock_annual as independent,
)
from scripts.research import annual_stock_scope as ordinary, bank_stock_scope as banks

BANK = "74a78ff7988b894179ea37050a18fb15b663144a73023dc59c931e562a8448a8"
PRIMARY = "d1e9169b06d2687e7f3edb8258af368df962ba20ac7d09fe48e2faeb363c4246"
INDEX = store.Request("cninfo", "issuer_directory", {"url": src.STOCKS}, store.CN_DIRECTORY)


def scope(cohort):
    group = banks.read(BANK)
    if cohort == "banks":
        return group
    if cohort == "shortlist":
        return (*group, *ordinary.read(PRIMARY))
    if cohort != "all":
        raise ValueError("unknown company-year audit population")
    with market._guard():
        names, keys, _ = independent.plan(PRIMARY)
    joined = tuple(dict.fromkeys((*group, *keys)))
    if (
        len(joined) != 2576 or store.digest(names) != archive.UNIVERSE
        or not {k[0] for k in joined} <= set(names)
    ):
        raise ValueError("unexpected annual audit scope")
    return joined


def request(symbol, org, page, *, index, page_size=src.PAGE):
    return store.Request("cninfo", "annual_announcements", dict(
        url=src.ARCHIVE, index=index, symbol=symbol, org=org,
        form=src.form(symbol, org, page, page_size=page_size),
    ), store.CN_REPORTS)


def _stored(dataset):
    with market._guard():
        names, rows = store.read(dataset)
    if store.digest(names) != archive.UNIVERSE:
        raise ValueError("changed annual security population")
    _, _, n, space = store._rules(dataset)
    for cap in rows.values():
        n -= 1
        space -= len(cap.raw.encode())
    if n < 0 or space < 0:
        raise ValueError("unbounded catalogue")
    return names, rows, [n, space]


def _capture(client, query, budget):
    if budget[0] <= 0 or budget[1] < src.LIMIT:
        raise ValueError("filing page budget exhausted")
    raw = ""
    try:
        raw = src.fetch(client, query.params.get("form"))
        if query == INDEX:
            count = len(src.codes(raw))
        else:
            p = query.params
            count = len(src.parse(
                raw, p["symbol"], p["org"], int(p["form"]["pageNum"]),
                page_size=int(p["form"]["pageSize"]),
            )[1])
        result = store.Capture(query, datetime.now(UTC), raw, count)
    except (KeyError, TypeError, ValueError) as exc:
        # Keep rejected public data records for diagnosis, never an error page.
        try:
            body = json.loads(raw)
            if not isinstance(body, dict) or not any(
                isinstance(body.get(k), list) for k in ("announcements", "stockList")
            ):
                raw = ""
        except ValueError:
            raw = ""
        reason = exc.reason if isinstance(exc, src.SourceError) else "rejected_payload"
        result = store.Capture(query, datetime.now(UTC), raw, 0, reason)
    result.packet()
    budget[0] -= 1
    budget[1] -= len(result.raw.encode())
    return result


def _master(client, persist):
    names, rows, budget = _stored(store.CN_DIRECTORY)
    if any(cap.request != INDEX for cap in rows.values()):
        raise ValueError("unrecognized issuer index request")
    if not any(not cap.error for cap in rows.values()):
        if not persist:
            raise ValueError("missing raw issuer index")
        receipt = _capture(client, INDEX, budget)
        archive._save([receipt], names)
        if receipt.error:
            raise ValueError("issuer directory unavailable: "+receipt.error)
        return _master(None, False)
    valid = [(i, cap) for i, cap in rows.items() if not cap.error]
    if len(valid) != 1:
        raise ValueError("unrecognized issuer index revision")
    batch, cap = valid[0]
    records = src.codes(cap.raw)
    if cap.count != len(records):
        raise ValueError("invalid issuer directory")
    errors = {i: c.error for i, c in rows.items() if c.error}
    return names, batch, cap.packet()["response_sha256"], records, errors


def _plan(symbol, org, index, history):
    """Accept one coherent success prefix. Only complete legacy plans are reusable."""
    pages, sizes = {}, set()
    for batch, cap in history:
        q = cap.request
        try:
            form = q.params["form"]
            size, page = int(form["pageSize"]), int(form["pageNum"])
            expected = request(symbol, org, page, index=index, page_size=size)
        except (KeyError, TypeError, ValueError):
            raise src.SourceError("invalid_catalogue_query") from None
        if q.key != expected.key or q != expected:
            raise src.SourceError("different_issuer_index_or_query")
        sizes.add(size)
        if len(sizes) > 1:
            raise src.SourceError("mixed_page_sizes")
        if page in pages:
            raise src.SourceError("competing_page_versions")
        pages[page] = batch, cap
    if not pages:
        return src.CURRENT_PAGE, pages
    if sorted(pages) != list(range(1, len(pages)+1)):
        raise src.SourceError("noncontiguous_pages")
    size, = sizes
    total, blocks = src.prefix(
        (pages[i][1].raw for i in sorted(pages)), symbol, org, page_size=size,
    )
    if size == src.PAGE and len(pages)*size < total:
        raise src.SourceError("incomplete_legacy_pages")
    return size, {i: (*pages[i], total, block) for i, block in enumerate(blocks, 1)}


def _read(client, targets, *, persist):
    names, index, digest, codes, index_errors = _master(client, persist)
    other, rows, budget = _stored(store.CN_REPORTS)
    if names != other:
        raise ValueError("issuer population changed")
    companies = tuple(dict.fromkeys(s for s, _ in targets))
    selected, universe = set(companies), set(names)
    if not selected <= universe:
        raise ValueError("foreign annual reports")
    history, failures, quarantined, evidence = defaultdict(list), {}, {}, {}
    for batch, cap in rows.items():
        symbol = cap.request.params.get("symbol")
        if symbol not in universe:
            raise ValueError("unidentified annual catalogue receipt")
        if symbol not in selected:
            continue
        packet = cap.packet()
        evidence[batch] = packet["request_sha256"], packet["response_sha256"], cap.count, cap.error
        if cap.error:
            # A failed request records an attempt only. It cannot complete,
            # veto or select a pagination plan, even after an issuer change.
            params = cap.request.params
            form = params.get("form")
            if not isinstance(form, dict):
                raise ValueError("invalid failed catalogue request")
            failures[batch] = dict(
                symbol=symbol, reason=cap.error, page=form.get("pageNum"),
                org=params.get("org"), index=params.get("index"),
                page_size=form.get("pageSize"), response_sha256=packet["response_sha256"],
            )
        else:
            history[symbol].append((batch, cap))
    buffer = archive._Buffer()
    pending, proofs, jobs = [], [], {}
    unknown, not_fetched, acquired = [], [], 0
    try:
        for symbol in companies:
            org = src.issuer(codes, symbol)
            if org is None and not history[symbol]:
                unknown.append(symbol)
                continue
            try:
                if org is None:
                    raise src.SourceError("unresolved_archived_issuer")
                page_size, prior = _plan(symbol, org, index, history[symbol])
            except src.SourceError as exc:
                quarantined[symbol] = dict(
                    reason=exc.reason, batches=[batch for batch, _ in history[symbol]],
                )
                continue
            size, page, payloads, ids, expected = 1, 1, [], [], None
            while page <= size:
                q = request(symbol, org, page, index=index, page_size=page_size)
                if page in prior:
                    batch, cap, n, items = prior.pop(page)
                elif persist:
                    sleep(1.1)
                    cap = _capture(client, q, budget)
                    batch = None
                    pending.append(cap)
                    acquired += 1
                    if len(pending) == store.MAX_GROUP:
                        buffer(pending, names)
                        pending.clear()
                    if cap.error or cap.request != q:
                        raise ValueError(
                            f"issuer page unavailable: {symbol} {page_size=} {page=} {cap.error}"
                        )
                    n, items = src.parse(cap.raw, symbol, org, page, page_size=page_size)
                else:
                    not_fetched.append(symbol)
                    break
                if cap.count != len(items) or expected is not None and n != expected:
                    raise ValueError("inconsistent announcement count")
                expected = n
                size = (n + page_size - 1)//page_size
                payloads.append(cap.raw)
                ids.append(batch)
                if batch is not None:
                    proofs.append((batch, q.key, evidence[batch][1], n, len(items)))
                page += 1
            else:
                if prior:
                    raise ValueError("unconsumed annual catalogue pages")
                entries = src.complete(payloads, symbol, org, page_size=page_size)
                if None not in ids:
                    jobs[symbol] = tuple((e, ids[j//page_size]) for j, e in enumerate(entries))
    finally:
        if pending:
            buffer(pending, names)
        buffer.flush(wait=True)
    if acquired:
        return _read(None, targets, persist=False)
    if len(jobs) + len(unknown) + len(not_fetched) + len(quarantined) != len(companies):
        raise ValueError("unaccounted catalogue companies")
    consumed = [batch for batch, *_ in proofs]
    consumed.extend(failures)
    consumed.extend(batch for item in quarantined.values() for batch in item["batches"])
    if len(consumed) != len(evidence) or set(consumed) != evidence.keys():
        raise ValueError("unaccounted or reused catalogue receipts")
    stats = Counter(v.kind for cases in jobs.values() for v, _ in cases)
    return jobs, dict(
        diagnostic_only=True, research_only=True, pit_verified=False, automatic_promotion=False,
        stock_years=len(targets), target_sha256=store.digest(sorted(targets)), index=index,
        index_sha256=digest, index_rows=len(codes), companies=len(companies),
        archived_companies=len(jobs), pages=len(proofs), announcements=stats.total(),
        kinds=dict(stats), no_code=unknown, not_fetched=not_fetched,
        quarantined=quarantined, failed_pages=failures, index_errors=index_errors,
        scoped_receipts=len(evidence), other_receipts=len(rows)-len(evidence),
        evidence_sha256=store.digest(evidence),
        receipts_sha256=store.digest(proofs),
    )


def collect(cohort="banks", *, persist=False):
    targets = scope(cohort)
    if not persist:
        return _read(None, targets, persist=False)
    with httpx.Client() as client:
        return _read(client, targets, persist=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cohort", choices=("banks", "shortlist", "all"), default="banks")
    parser.add_argument("--collect", action="store_true")
    opt = parser.parse_args()
    _, proof = collect(opt.cohort, persist=opt.collect)
    print(json.dumps(proof, ensure_ascii=False))
    if proof["not_fetched"] or proof["quarantined"]:
        raise SystemExit(1)
