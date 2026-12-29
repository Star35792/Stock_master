"""Resolve nine missing public copies without expanding the first-notice rule.

Caller owns the annual read lock. Only research audit cohorts contain these
keys. A CNINFO republication of an SSE notice is not an independent statement.
"""

from dataclasses import replace
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.data_sources import annual_notices, cninfo_annual as cn
from app.models.raw import ImportBatch
from scripts.ingest import annual_evidence as store

# The 2016 titles are two identical uncertain mirror listings. Use the
# unambiguous CNINFO summaries instead, retaining both catalogue receipts.
CN = {
    ("600193.SH", 2016): (36786, "1203428813"),
    ("600247.SH", 2016): (36793, "1203429004"),
    ("600297.SH", 2016): (36799, "1203429028"),
    ("600485.SH", 2016): (36811, "1203443144"),
    ("600811.SH", 2016): (36833, "1203443299"),
}
# These cannot be identified by title on CNINFO. Require the attachment
# classified as 年报摘要 by the SSE issuer-specific category search.
SSE = {
    ("600462.SH", 2024): (29721, "2025-04-30", "7XES"),
    ("603388.SH", 2020): (29733, "2021-04-15", "15"),
    ("600293.SH", 2022): (30218, "2023-04-25", "C08E"),
    ("600791.SH", 2023): (30220, "2024-04-27", "9CHE"),
}
LATE = {
    "600193.SH": "AN201704290540260179",
    "600247.SH": "AN201704290540372619",
    "600297.SH": "AN201704290540372610",
    "600485.SH": "AN201704290540736960",
    "600811.SH": "AN201704290540808451",
}
# Independently reviewed public covers / statutory disclosure pages for
# the exact SSE entries above. Newspaper pages can include unrelated notices.
COPIES = {
    ("600462.SH", 2024): ("cs", "https://epaper.cs.com.cn/zgzqb/images/2025-04/30/B812/zqB81230.pdf"),
    ("600293.SH", 2022): (
        "stcn", "https://epaper.stcn.com/att/202304/25/38a305b7-b0fc-450a-99df-925d31dd75ab.pdf",
    ),
    ("603388.SH", 2020): ("cninfo", "https://static.cninfo.com.cn/finalpage/2021-04-15/1209693000.PDF"),
    ("600791.SH", 2023): ("cninfo", "https://static.cninfo.com.cn/finalpage/2024-04-27/1219877122.PDF"),
}
ALTERNATES = {
    ("603388.SH", 2020): (
        "sina", "https://file.finance.sina.com.cn/211.154.219.97:9494/MRGG/"
        "CNSESH_STOCK/2021/2021-4/2021-04-15/7048022.PDF",
    ),
    ("600791.SH", 2023): ("cs", "https://epaper.cs.com.cn/zgzqb/images/2024-04/27/B448/zqB44827.pdf"),
}


def _read(symbols):
    with store.control() as con, Session(bind=con) as db:
        indices = dict(store._captures(db, dataset=store.CN_DIRECTORY))
        field = ImportBatch.request_params["request"]["symbol"].as_string()
        ids = tuple(db.scalars(select(ImportBatch.id).where(
            ImportBatch.dataset == store.CN_REPORTS, ImportBatch.status == "success",
            field.in_(symbols),
        )))
        if not len(symbols) <= len(ids) <= 4 * len(symbols):
            raise ValueError("unexpected summary catalogue size")
        pages = dict(store._captures(db, ids, dataset=store.CN_REPORTS))
    return indices, pages


def _links(keys, indices, pages):
    from scripts.ingest import collect_cninfo_annual as catalogue

    ok = [(i, c) for i, c in indices.items() if not c.error]
    if len(ok) != 1 or any(c.request != catalogue.INDEX for c in indices.values()):
        raise ValueError("unverified summary index")
    index, master = ok[0]
    codes = cn.codes(master.raw)
    if master.count != len(codes):
        raise ValueError("unexpected summary index count")
    links = {}
    for k in keys:
        symbol, year = k
        org = cn.issuer(codes, symbol)
        history = [(i, c) for i, c in pages.items() if c.request.params["symbol"] == symbol]
        if not org or not history or any(c.error for _, c in history):
            raise ValueError("unverified summary history")
        size, blocks = catalogue._plan(symbol, org, index, history)
        rows = cn.complete(
            (blocks[i][1].raw for i in sorted(blocks)), symbol, org, page_size=size,
        )
        matches = [
            (blocks[i // size + 1][0], n) for i, n in enumerate(rows)
            if n.year == year and n.kind == "summary"
        ]
        if len(matches) != 1:
            raise ValueError("ambiguous summary edition")
        batch, notice = matches[0]
        revisions = [n.day for n in rows if n.year == year and n.kind == "revision"]
        if (
            (batch, notice.article) != CN[k] or notice.symbol != symbol
            or notice.issuer != org or any(d <= notice.day for d in revisions)
            or any(n.year == year and n.kind == "full" and n.day < notice.day for n in rows)
        ):
            raise ValueError("wrong summary edition")
        link = dict(
            article=notice.article, title=notice.title, org=org, index_batch=index,
            index_sha256=master.packet()["response_sha256"], catalogue_batch=batch,
            catalogue_sha256=pages[batch].packet()["response_sha256"],
        )
        links[k] = notice, link, min(revisions, default=None)
    return links


def _official(k, event, candidates):
    if k in CN:
        batch, day, tail = 25257, "2017-04-29", "2016_nzy"
        folder = "c"
    else:
        batch, day, suffix = SSE[k]
        tail, folder = day.replace("-", "") + "_" + suffix, "c/new"
    path = f"/disclosure/listedinfo/announcement/{folder}/{day}/{k[0][:6]}_{tail}.pdf"
    first = [(n, b) for n, b in candidates if n.day == event.day]
    if len(first) != 1:
        raise ValueError("ambiguous SSE summary")
    n, source = first[0]
    if (
        (event.symbol, event.year) != k or (n.symbol, n.year) != k or event.files
        or n.kind != "original_candidate" or str(n.day) != day
        or source != batch or event.official_batch != batch
        or n.document_id != path or event.official_id != path
        or n.url != annual_notices._SH_FILES + path
    ):
        raise ValueError("unverified SSE summary")
    return n


def _late_copy(k, original, batch, listings, receipt, linked):
    # The general mirror index and a separate day search returned identical
    # references to *one* object. May 4 is later than the April 29 notice.
    if len(listings) != 2:
        raise ValueError("incomplete late-copy references")
    (a, first), (b, second) = sorted(listings, key=lambda x: x[1])
    if (
        a != b or first == second or a.article != LATE[k[0]] or a.status != "uncertain"
        or (a.symbol, a.year) != k or a.day != original.day
        or a.title != k[0][:6] + ":" + original.title
        or datetime.fromisoformat(a.published_at[:19]).date().isoformat() != "2017-05-04"
    ):
        raise ValueError("conflicting late-copy references")
    q = receipt(original, batch, "eastmoney", a.url, copy=(a, first))
    return replace(q, params=dict(
        **q.params, audit_only_copy=True, repeat_listing_batch=second,
        cninfo_request_sha256=linked.key,
    ))


def extend(directory, official, receipt, *, mirrors=None):
    gaps = {
        k: _official(k, event, official[k]) for k, event in directory.items()
        if event.status == "no_copy" and (k in CN or k in SSE)
    }
    wanted = sorted(gaps.keys() & CN.keys())
    links = _links(wanted, *_read(tuple(s for s, _ in wanted))) if wanted else {}
    for k, original in gaps.items():
        event = directory[k]
        end = event.invalidated
        if k in CN:
            notice, link, revision = links[k]
            if notice.day != event.day:
                raise ValueError("wrong summary publication date")
            request = receipt(original, event.official_batch, "cninfo", notice.url)
            request = replace(request, params={**request.params, **link})
            files = (request,)
            if mirrors is not None:
                late = _late_copy(
                    k, original, event.official_batch, mirrors.get(k, ()), receipt, request,
                )
                files = (late, request)
            if revision and (not end or revision < end):
                end = revision
        else:
            request = receipt(original, event.official_batch, "sse", original.url)
            channel, url = COPIES[k]
            alternate = receipt(original, event.official_batch, channel, url)
            alternate = replace(alternate, params=dict(
                **alternate.params, audit_only_copy=True, sse_request_sha256=request.key,
            ))
            files = (alternate, request)
            if k in ALTERNATES:
                secondary = receipt(original, event.official_batch, *ALTERNATES[k])
                public = replace(secondary, params=dict(
                    **secondary.params, audit_only_copy=True,
                    listed_cninfo_request_sha256=alternate.key,
                ))
                files = (public, *files)
            if k == ("600791.SH", 2023):
                # The exchange titles both copies as an annual report. The
                # independent public catalogue labels the FULL text "报告2".
                # Only attachment 10114047 has the matching summary cover.
                mirror = receipt(
                    original, event.official_batch, "sina",
                    "https://file.finance.sina.com.cn/211.154.219.97:9494/MRGG/"
                    "CNSESH_STOCK/2024/2024-4/2024-04-27/10114047.PDF",
                )
                files = (replace(mirror, params=dict(
                    **mirror.params, audit_only_copy=True, sse_request_sha256=request.key,
                    listed_cninfo_request_sha256=alternate.key,
                )), *files)
        directory[k] = replace(event, status="matched", invalidated=end, files=files)
