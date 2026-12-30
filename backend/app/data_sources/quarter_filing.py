"""Original Q1/Q3 catalogues. Cross-channel matches identify documents, not earnings."""

import json
import re
from dataclasses import dataclass
from datetime import date, datetime
from unicodedata import normalize

from app.data_sources import annual_mirrors as mirror, cninfo_annual as portal

QUARTER = re.compile(
    r"(?<![0-9])(20[0-9]{2})(?:年(?:度)?)?第?([一三13])季度?报告"
)
CORRECTION = re.compile(
    r"更正|修订|更新|补充|修正|修改|调整|取消|更改|重述|撤回|作废|勘误|重新披露"
)
INDIRECT = re.compile(r"子公司|代为|参股|附属|下属|关联方|提示性|英文|英语|境外|H股|翻译|附件")
COLUMN = {1: "001001001003001", 3: "001001001004001"}
STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9:]{8}(:[0-9]{3})?")


def normalized(value):
    return "".join(normalize("NFKC", value).split())


def period(title):
    matches = QUARTER.findall(normalized(title))
    if len(matches) != 1:
        return None
    year, q = matches[0]
    return int(year), 1 if q in {"一", "1"} else 3


def status(title):
    clean = normalized(title)
    if INDIRECT.search(clean):
        return "indirect"
    if CORRECTION.search(clean):
        return "revision"
    found = QUARTER.search(clean)
    if not found or not period(clean) or re.search(r"关于|业绩|解读|审核|摘要|公告|披露", clean):
        return "uncertain"
    return {
        "": "original", "全文": "original", "(全文)": "original",
        "正文": "abridged", "(正文)": "abridged",
    }.get(clean[found.end():], "uncertain")


@dataclass(frozen=True, slots=True)
class Copy:
    item: mirror.Filing
    batch: int
    full: bool


def copies(raw, args, page, batch):
    """Use only a complete directory checked by mirror.complete and bound to its query."""
    _, parsed = mirror._read(raw, *args, page)
    expected = {s[:6]: s for s in args[1]}
    for (article, day, _), item in zip(parsed, json.loads(raw)["data"]["list"], strict=True):
        label = item["title"]
        kind = status(label)
        term = period(label)
        if not term or kind == "indirect":
            continue
        year, q = term
        stamp = item.get("eiTime") or ""
        codes = item["codes"]
        columns = {row["column_code"] for row in item["columns"]}
        if (
            kind == "original" and (
                len(codes) != 1 or not STAMP.fullmatch(stamp)
                or datetime.strptime(stamp[:19], "%Y-%m-%d %H:%M:%S").date() > day
            )
        ):
            kind = "uncertain"
        for code in sorted({r["stock_code"] for r in codes} & expected.keys()):
            symbol = expected[code]
            yield (symbol, year, q), Copy(
                mirror.Filing(symbol, year, day, article, label, kind, stamp),
                batch, columns == {COLUMN[q]},
            )


@dataclass(frozen=True, slots=True)
class Selection:
    status: str
    primary: portal.Notice | None = None
    reference: int | None = None
    copy: Copy | None = None
    invalidated: date | None = None
    ambiguous_titles: tuple[str, ...] = ()


def match(key, catalog, mirrors):
    """Only a uniquely dated full-text match can be proposed for body review."""
    symbol, year, q = key
    if not catalog:
        return Selection("no_directory_entry")
    entries = []
    for batch, row in catalog:
        if row.symbol != symbol or row.kind == "different_security":
            raise ValueError("different issuer in quarterly scope")
        if INDIRECT.search(normalized(row.title)):
            continue
        if period(row.title) == (year, q):
            entries.append((batch, row, status(row.title)))
        elif CORRECTION.search(normalized(row.title)) and str(year) in row.title:
            entries.append((batch, row, "revision"))
    if not entries:
        return Selection("year_unmatched")
    if any(
        (v.item.symbol, v.item.year) != (symbol, year) or period(v.item.title) != (year, q)
        for v in mirrors
    ):
        raise ValueError("unmatched quarterly copy")
    first = min(r.day for _, r, _ in entries)
    table = [(b, r) for b, r, kind in entries if kind == "original" and r.day == first]
    titles = tuple(r.title for _, r, _ in entries if r.day == first)
    if (
        not table or any(r.day == first and k in {"revision", "uncertain"} for _, r, k in entries)
        or any(c.item.day < first or (
            c.item.day == first and c.item.status == "revision"
        ) for c in mirrors)
    ):
        return Selection("unclear_first", ambiguous_titles=titles)
    if first.year != year or first <= date(year, 3*q, 31 if q == 1 else 30):
        return Selection("unexpected_date")
    changed = [r.day for _, r, kind in entries if r.day > first and kind != "abridged"]
    changed += [
        c.item.day for c in mirrors if c.item.day > first and c.item.status != "abridged"
    ]
    effective_end = min(changed, default=None)
    if len(table) > 1:
        # Unlabelled full and short forms may share the same title. Do not
        # choose the earlier id or larger file without independent evidence.
        return Selection("multiple_originals", ambiguous_titles=titles)
    batch, notice = table[0]
    confirmed = [
        c for c in mirrors if c.item.day == first and c.full and c.item.status == "original"
    ]
    if len(confirmed) != 1:
        return Selection(
            "ambiguous_mirror" if confirmed else "no_same_day_mirror",
            notice, batch, invalidated=effective_end, ambiguous_titles=titles,
        )
    return Selection("matched", notice, batch, confirmed[0], effective_end)
