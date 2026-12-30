"""Build immutable, addressable original bytes with bounded Parquet read batches."""

from collections import Counter

from app.database import original_parts as parts

# A single vector must fit readers with 384 MB and no spill. Consecutive IDs
# also let the Parquet reader discard unrelated files on an indexed lookup.
MAX_BYTES = 16 << 20
MAX_DOCUMENTS = 256


def _documents(c, family, *, ordered):
    source = "src.metadata.json_body_history"
    column = "pdf" if family == "filing" else "body"
    where = f"{column} IS NOT NULL"
    if family == "parameters":
        source = "src.metadata.json_body"
        where += " AND id>0"
    elif family not in parts.FAMILIES:
        raise ValueError(family)
    order = "ORDER BY id" if ordered else ""
    with c.cursor() as cursor:
        cursor.execute(f"SELECT id,{column} FROM {source} WHERE {where} {order}")
        while rows := cursor.fetchmany(4):
            for owner, raw in rows:
                yield owner, raw if column == "pdf" else raw.encode()


def _write(c, name, ids, gaps, slots):
    c.execute(f"""
        INSERT INTO vault.main.{name}
        SELECT unnest(?::BIGINT[]), unnest(?::BLOB[][]), unnest(?::INTEGER[][])
    """, [ids, gaps, slots])


def materialize(c, family):
    counts = Counter()
    pdf = family == "filing"
    for _, blob in _documents(c, family, ordered=False):
        counts.update(key for _, _, key in parts.spans(blob, pdf=pdf))
    keys = sorted(k for k, n in counts.items() if n > 1)
    positions = {key: i for i, key in enumerate(keys, 1)}
    expected = sum(counts[k] for k in keys)
    del counts
    content = [None] * len(keys)

    def resolve(key, value):
        slot = positions.get(key)
        if slot is None:
            return None
        if content[slot - 1] is None:
            content[slot - 1] = bytes(value)
        elif content[slot - 1] != value:
            raise ValueError("source fragment hash collision")
        return slot

    c.execute(f"""
        CREATE TABLE vault.main.{family}(id BIGINT, gaps BLOB[], slots INTEGER[]);
        CREATE TABLE vault.main.{family}_dictionary(digests BLOB[], contents BLOB[])
    """)
    total = saved = refs = size = 0
    ids, gaps, slots = [], [], []
    for owner, raw in _documents(c, family, ordered=True):
        residue, pointers = parts.split(raw, pdf=pdf, resolve=resolve)
        if (size + len(raw) > MAX_BYTES or len(ids) == MAX_DOCUMENTS) and ids:
            _write(c, family, ids, gaps, slots)
            ids, gaps, slots = [], [], []
            size = 0
        ids.append(owner)
        gaps.append(residue)
        slots.append(pointers)
        size += len(raw)
        saved += len(raw) - sum(map(len, residue))
        refs += len(pointers)
        total += 1
    if ids:
        _write(c, family, ids, gaps, slots)
    if not total or refs != expected or None in content:
        raise ValueError("incomplete document inventory")
    c.execute(f"INSERT INTO vault.main.{family}_dictionary VALUES (?::BLOB[], ?::BLOB[])",
              [keys, content])
    return dict(rows=total, unique=len(keys), references=refs, saved=saved-sum(map(len, content)))


def build(c):
    c.execute("SET GLOBAL threads=1; BEGIN")
    for family in parts.FAMILIES:
        print(family, materialize(c, family), flush=True)
    c.execute("COMMIT")
