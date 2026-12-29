"""Link original issuer summaries to dated exchange pages and optional public copies."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from unicodedata import normalize

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.data_sources import (
    annual_legacy,
    annual_mirrors,
    annual_notices as ann,
    issuer_filing as pdf,
)
from app.models.raw import ImportBatch
from scripts.ingest import (
    annual_evidence as store,
    collect_annual_aliases as aliases,
    collect_annual_checks as checks,
    collect_annual_evidence as annual,
    collect_annual_mirrors as copies,
)


@dataclass(frozen=True, slots=True)
class Index:
    symbol: str
    year: int
    day: date | None
    invalidated: date | None
    status: str
    official_id: str | None
    official_batch: int | None
    files: tuple[store.Request, ...]


def _official(wanted):
    _, prior = annual.load(store.NOTICES)
    records = defaultdict(list)
    proof = []
    for plan in ann.plans():
        raw = []
        top = 1
        while len(raw) < top:
            n = len(raw) + 1
            q = checks.notice(plan, n)
            if q.key not in prior:
                raise ValueError(f"unverified exchange coverage {plan} page {n}")
            batch, c = prior.pop(q.key)
            page = ann.parse(c.raw, plan, n)
            if c.request != q or c.count != page.row_count or c.error:
                raise ValueError("changed official filing page")
            top = page.pages
            raw.append(page)
            proof.append((batch, c.packet()["response_sha256"], page.row_count))
            for item in page.notices:
                key = item.symbol, item.year
                if key in wanted:
                    records[key].append((item, batch))
        # Verify the entire sequence. Resolve multiple candidates by their actual
        # dates below. A subsequent version must not erase its predecessor.
        ann.complete(plan, raw)
    if prior:
        raise ValueError("unexpected exchange page")
    return records, dict(
        pages=len(proof), records=sum(p[2] for p in proof), digest=store.digest(proof),
    )


def _receipt(item, batch, channel, url, *, copy=None, company=None):
    pdf.check(channel, url)
    link = dict(
        symbol=item.symbol, fiscal_year=item.year, announced=str(item.day),
        exchange_batch=batch, exchange_id=item.document_id, url=url,
    )
    if copy is not None:
        mirror, ref = copy
        link.update(mirror_batch=ref, article=mirror.article, published_at=mirror.published_at)
        if review := annual_mirrors.REVIEWED.get(mirror.article):
            if any(link[k] != review[k] for k in (
                "symbol", "fiscal_year", "announced", "exchange_id",
            )):
                raise ValueError("unmatched reviewed issuer summary")
            link.update(review=review.copy(), legal_name=review["legal_name"])
    if company:
        link["legal_name"] = company
    if item.kind == "historical_name":
        link["historical_name"] = annual_legacy.RENAMED[item.document_id].name
    if item.kind == "historical_summary":
        link["approved_sha256"] = annual_legacy.REPORTS[item.symbol, item.year].sha256
    return store.Request(channel, "issuer_annual_summary", link, store.DOCUMENTS)


def _quarantine(original, mirrors):
    """Preserve a uniquely identified title correction without certifying its prior version."""
    if len(original) != 1 or original[0][0].kind != "revision":
        return None
    notice, batch = original[0]
    title = "".join(normalize("NFKC", notice.title).split())
    if (
        not notice.symbol.endswith(".SH") or not title.endswith("年度报告摘要(标题修订)")
        or not notice.document_id.split("/")[-1].startswith(notice.symbol[:6] + "_")
    ):
        return None
    copies = [
        (x, i) for x, i in mirrors if x.day == notice.day and x.status == "revision"
        and "".join(normalize("NFKC", x.title).split()).split(":", 1)[-1] == title
    ]
    if len(copies) != 1:
        return None
    copy = copies[0]
    q = _receipt(notice, batch, "eastmoney", copy[0].url, copy=copy)
    capture = store.Request(q.source, "quarantined_title_revision", q.params, q.dataset)
    return Index(
        notice.symbol, notice.year, notice.day, None, "unresolved_first_notice",
        notice.document_id, batch, (capture,),
    )


def match(key, official, mirrors):
    s, y = key
    if any((x.symbol, x.year) != key for x, _ in (*official, *mirrors)):
        raise ValueError("foreign issuer in annual directory")
    def translation(item):
        text = "".join(normalize("NFKC", item.title).split())
        return text.endswith(("年度报告摘要(英文版)", "年度报告摘要(英文)"))

    # A translation is neither a second original nor evidence of an amendment.
    official = [(x, i) for x, i in official if not translation(x)]
    other = min((x.day for x, _ in mirrors if x.status in ("original_candidate", "revision")
                 and not translation(x)), default=None)
    if not official:
        return Index(s, y, other, None, "no_exchange_record", None, None, ())
    day = min(n.day for n, _ in official)
    if other is not None and other < day:
        return Index(s, y, other, None, "earlier_unverified_notice", None, None, ())
    original = [(n, i) for n, i in official if n.day == day]
    allowed = ("original_candidate", "named_candidate", "historical_name", "historical_summary")
    if len(original) != 1 or original[0][0].kind not in allowed:
        if retained := _quarantine(original, mirrors):
            return retained
        return Index(s, y, day, None, "unresolved_first_notice", None, None, ())
    n, batch = original[0]
    if (n.symbol, n.year) != key or day.year != y + 1:
        raise ValueError("foreign exchange listing")
    if any(f.day <= day and f.status == "revision" for f, _ in mirrors):
        return Index(s, y, day, None, "early_revision", n.document_id, batch, ())
    changed = [x.day for x, _ in official if x.day > day]
    changed.extend(x.day for x, _ in mirrors if x.day > day and x.status == "revision")
    # An official change disables the old record on the next decision day only.
    end = min(changed, default=None)
    matching = [
        (f, ref) for f, ref in mirrors
        if (f.symbol, f.year, f.day) == (s, y, day) and f.status == "original_candidate"
        and datetime.fromisoformat(f.published_at[:19]).date() <= day
    ]
    company, corroboration = None, None
    if n.kind in ("historical_name", "historical_summary"):
        old = annual_legacy.RENAMED.get(n.document_id)
        report = annual_legacy.REPORTS.get(key)
        copy = matching[0][0] if len(matching) == 1 else None
        checked = copy is not None and (
            n.kind == "historical_name" and old is not None
            and (old.code+".SZ", old.year) == key and copy.article == old.article
            and annual_legacy.compact(n.title) == old.title == annual_legacy.compact(copy.title)
            or n.kind == "historical_summary" and report is not None
            and n.document_id == report.path and str(n.day) == report.day
            and annual_legacy.compact(n.title) == report.title
            and copy.article == report.article
            and annual_legacy.compact(copy.title) == report.mirror_title
        )
        if not checked:
            return Index(s, y, day, end, "unresolved_first_notice", n.document_id, batch, ())
        corroboration = matching[0]
    if n.kind == "named_candidate":
        # Rare legal-name formats or miscategorised notices need an independent
        # single-issuer summary listing and a second identity check on page one.
        title = "".join(normalize("NFKC", n.title).split())
        other_title = (
            "".join(normalize("NFKC", matching[0][0].title).split()) if len(matching) == 1 else ""
        )
        if not other_title or (
            other_title != title if s.endswith(".SZ") else other_title.split(":", 1)[-1] != title
        ):
            return Index(s, y, day, end, "unresolved_first_notice", n.document_id, batch, ())
        company = ann.annual_title(title, y)[0].split(":")[-1]
        corroboration = matching[0]
    docs = []
    if s.endswith(".SZ"):
        docs.append(_receipt(n, batch, "szse", n.url, copy=corroboration, company=company))
    if len(matching) == 1:
        docs.append(_receipt(
            n, batch, "eastmoney", matching[0][0].url, copy=matching[0], company=company,
        ))
    return Index(
        s, y, day, end, "matched" if docs else "no_copy", n.document_id, batch, tuple(docs),
    )


def signature(directory):
    return store.digest([
        (k, v.day, v.invalidated, v.status, v.official_id, v.official_batch,
         [q.key for q in v.files]) for k, v in sorted(directory.items())
    ])


def catalog(keys):
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate procurement targets")
    official, proof = _official(set(keys))
    mirrors = copies.lookup(keys)
    proof["targeted"] = aliases.extend(keys, official, mirrors)
    directory = {
        k: match(k, official.get(k, ()), mirrors.get(k, ())) for k in keys
    }
    # This runs under the caller's read lock, only for reviewed gaps. No requests
    # for an existing copy, an unlisted issuer or a disputed edition are altered.
    from scripts.ingest import annual_summary_copies

    annual_summary_copies.extend(directory, official, _receipt, mirrors=mirrors)
    proof.update(
        lookup=Counter(v.status for v in directory.values()),
        subsequent_notices=sum(v.invalidated is not None for v in directory.values()),
        selection=signature(directory),
    )
    return directory, proof


def existing(directory):
    """Read only headers here. Full PDF and lineage verification precedes any consumption."""
    wanted = {q.key: key for key, event in directory.items() for q in event.files}
    size, used, good, errors = 0, 0, defaultdict(list), Counter()
    with store.control() as con, Session(bind=con) as db:
        universe = store.universe(db)
        stmt = select(ImportBatch).where(ImportBatch.dataset == store.DOCUMENTS)
        for b in db.scalars(stmt):
            packet = b.request_params
            req = store.Request(b.source_name, packet["kind"], packet["request"], store.DOCUMENTS)
            if req.key != packet["request_sha256"]:
                raise ValueError("unexpected stored issuer document")
            size += packet["bytes"]
            used += 1
            k = req.params["symbol"], req.params["fiscal_year"]
            if k not in directory:
                # Another disjoint cohort consumes space but supplies no evidence here.
                continue
            if wanted.get(req.key) != k:
                raise ValueError("unexpected stored issuer document")
            if b.status == "failed":
                errors[b.error_message] += 1
                continue
            if b.status != "success" or b.row_count != 1:
                raise ValueError("invalid issuer filing")
            good[k].append(b.id)
    if store.digest(universe) != annual.UNIVERSE:
        raise ValueError("changed issuer population")
    return universe, (used, size), dict(good), errors
