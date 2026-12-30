"""Lossless boundaries in original vendor bytes. No PDF decoding or JSON reserialization."""

import hashlib
import re
from collections.abc import Iterator

# Include escaped JSON arrays inside response_json, and ordered symbol lists.
_SPACE = rb"(?:\s|\\[nrt])*"
_BOUNDARY = re.compile(
    rb"[\}\]]," + _SPACE + rb"(?=[\{\[])|\[" + _SPACE + rb"(?=[\{\[])|[\}\]]"
    + _SPACE + rb'(?=\])|(?<="symbols": )\[|(?<=")\](?=, )'
)
FAMILIES = ("filing", "response", "parameters")


def _streams(data: bytes) -> Iterator[tuple[int, int]]:
    """Keep framing in place. A false boundary can never change a byte."""
    at = 0
    while (marker := data.find(b"stream", at)) != -1:
        start = marker + 6
        if data.startswith(b"\r\n", start):
            start += 2
        elif data.startswith(b"\n", start):
            start += 1
        else:
            at = start
            continue
        end = data.find(b"endstream", start)
        if end == -1:
            return
        if end - start >= 512:
            yield start, end
        at = end + 9


def _records(data: bytes) -> Iterator[tuple[int, int]]:
    start = 0
    for match in _BOUNDARY.finditer(data):
        end = match.end()
        if end - start >= 120:
            yield start, end
        start = end
    if len(data) - start >= 120:
        yield start, len(data)


def spans(data: bytes, *, pdf: bool):
    view = memoryview(data)
    for start, end in (_streams(data) if pdf else _records(data)):
        yield start, end, hashlib.sha256(view[start:end]).digest()


def split(data: bytes, *, pdf: bool, resolve):
    """Store alternating unique gaps and references. Compare bytes on every hit."""
    gaps, slots = [], []
    cursor = 0
    for start, end, digest in spans(data, pdf=pdf):
        slot = resolve(digest, memoryview(data)[start:end])
        if slot is None:
            continue
        gaps.append(data[cursor:start])
        slots.append(slot)
        cursor = end
    gaps.append(data[cursor:])
    return gaps, slots


def render(gaps, selected, *, pdf: bool):
    # list_select projects only this document's members. Never capture the
    # whole dictionary in a lambda, which can replicate it per output row.
    pairs = f"list_zip({gaps}, {selected})"
    pieces = f"""list_transform({pairs}, x -> x[1] || coalesce(x[2], ''::BLOB))"""
    if pdf:
        return f"list_reduce({pieces}, (a,b) -> a || b)"
    return f"array_to_string(list_transform({pieces}, y -> decode(y)), '')::JSON"


def cold_scan(scans, family):
    if family not in FAMILIES:
        raise ValueError("unknown document family")
    pdf = family == "filing"
    value = render("r.gaps", "list_select(d.contents,r.slots)", pdf=pdf)
    payload = (f"NULL::JSON AS body, {value} AS pdf" if pdf
               else f"{value} AS body, NULL::BLOB AS pdf")
    return f"""SELECT r.id, {payload}, false AS is_part
        FROM {scans[family]} r CROSS JOIN {scans[family + "_dictionary"]} d"""
